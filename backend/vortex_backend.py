#!/usr/bin/env python3
"""Linux Vortex Terminal local sidecar.

The sidecar is deliberately dependency-light: the checked-in implementation uses
Python's standard library so a fresh Linux installation can boot the product
before optional FastAPI/Electron packaging is installed.  It owns all command
execution; the renderer is never allowed to spawn a process.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import pwd
import pty
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import sqlite3
import ssl
import stat
import struct
import subprocess
import sys
import termios
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    from .fileio import atomic_write, exclusive_file_lock, open_owner_binary, read_owner_text
except ImportError:  # pragma: no cover - direct script execution
    from fileio import atomic_write, exclusive_file_lock, open_owner_binary, read_owner_text  # type: ignore

_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def _load(name: str):
    try:
        return __import__(name, fromlist=["*"])
    except ImportError:
        return __import__("backend." + name, fromlist=["*"])

try:
    from .adapter_registry import ADAPTER_MANIFESTS, TOOL_CATALOG
    from .artifacts import ArtifactError, analyze_operation_http, analyze_path
    from .facts import parse_container_logs, parse_package_facts, parse_package_observation, parse_ssh_connection, parse_systemd_facts
    from .knowledge import retrieve as knowledge_retrieve
    from .network import resolve_targets, resolution_digest
    from .probe_cache import TTLCache
except ImportError:  # direct `python backend/vortex_backend.py`
    from adapter_registry import ADAPTER_MANIFESTS, TOOL_CATALOG
    from artifacts import ArtifactError, analyze_operation_http, analyze_path
    from facts import parse_container_logs, parse_package_facts, parse_package_observation, parse_ssh_connection, parse_systemd_facts
    from knowledge import retrieve as knowledge_retrieve
    from network import resolve_targets, resolution_digest
    from probe_cache import TTLCache

SCHEMA_VERSION = 1
APP_VERSION = "0.3.0"
REDACTION_RE = re.compile(
    r"(?i)(bearer\s+|basic\s+|token\s+|x-vortex-token\s*[=:]\s*|x-api-key\s*[=:]\s*|set-cookie\s*:\s*|cookie\s*:\s*|password\s*[=:]\s*|token\s*[=:]\s*|api[_-]?key\s*[=:]\s*|secret\s*[=:]\s*)([^\s,;]+)"
)
ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]*\.service$")
PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,127}(?::[a-z0-9]{1,32})?$")
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")

EXIT_CODES = {
    "success": 0,
    "failure": 1,
    "invalid_usage": 2,
    "unavailable": 3,
    "policy_denied": 4,
    "confirmation_required": 5,
    "command_failed": 6,
    "interrupted": 7,
    "timeout": 8,
    "integrity_failure": 9,
    "incompatible_state": 10,
}

CONTROLLED_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# PTY output is durable enough for reconnects, but it must not turn a noisy
# interactive process into an unbounded memory or SQLite allocation. A single
# read is at most 64 KiB. Event counts are high enough for typical small
# terminal chunks (hundreds of lines of scrollback) while the live ring is
# separately capped at 4 MiB so a pathological 64 KiB-per-event stream cannot
# grow without bound. Persisted replay keeps more events because typical
# chunks are far smaller than the read size.
PTY_READ_BYTES = 64 * 1024
PTY_MEMORY_EVENTS = 400
PTY_PERSISTED_EVENTS = 800
PTY_MEMORY_BYTES = 4 * 1024 * 1024
PTY_REPLAY_SESSIONS = 20

# stdout and stderr reader threads may get ahead of the executor, but by no
# more than this many 64 KiB chunks. The evidence cap bounds retained output;
# this queue bound separately caps transient producer/consumer buffering.
EXECUTION_OUTPUT_QUEUE_CHUNKS = 8

# Aggregate host probes are expensive when many tools/agents are listed by the
# UI or tests. These caches are deliberately short-lived and do not change the
# facts returned for a single execution-time integrity probe.
_SAFE_DIRS_CACHE: TTLCache = TTLCache(10.0)
_EXECUTABLE_LOOKUP_CACHE: TTLCache = TTLCache(10.0)
_EXECUTABLE_IDENTITY_CACHE: TTLCache = TTLCache(10.0)
_CAPABILITIES_CACHE: TTLCache = TTLCache(10.0)
_DEPENDENCIES_CACHE: TTLCache = TTLCache(10.0)
_TOOLS_REGISTRY_CACHE: TTLCache = TTLCache(10.0)
_TOOLS_CACHE: TTLCache = TTLCache(10.0)
_DOCTOR_CACHE: TTLCache = TTLCache(10.0)
_HOST_TOOLS_CACHE: TTLCache = TTLCache(10.0)


def clear_probe_caches() -> None:
    """Force a fresh probe pass. Used by tests, refresh actions, and fresh listings."""
    for cache in (_SAFE_DIRS_CACHE, _EXECUTABLE_LOOKUP_CACHE, _EXECUTABLE_IDENTITY_CACHE, _CAPABILITIES_CACHE, _DEPENDENCIES_CACHE, _TOOLS_REGISTRY_CACHE, _TOOLS_CACHE, _DOCTOR_CACHE, _HOST_TOOLS_CACHE):
        cache.clear()
    try:
        _load("tools.hostscan").invalidate_host_scan_cache()
    except Exception:
        pass
    _invalidate_gguf_scan()


def _invalidate_gguf_scan() -> None:
    """Force the next GGUF discovery to re-walk the model directories.

    Without this, a file dropped into the models folder stays invisible until
    the short scan TTL lapses, which reads as the app ignoring the folder.
    """
    try:
        _load("models.gguf").invalidate_scan_cache()
    except Exception:
        pass
    try:
        _load("models.router").invalidate_status_cache()
    except Exception:
        pass


def _fresh_probe_summary(handler: "VortexHandler") -> dict[str, Any]:
    """One forced re-probe of every subsystem, summarized for the UI.

    Each section degrades to an honest ``state`` on failure; the endpoint
    never raises, so a single broken probe cannot hide the rest.
    """
    settings = _load("config").load_settings()
    summary: dict[str, Any] = {}

    try:
        agents = _load("agents.council").discover()
        available = [agent for agent in agents if (agent.get("health") or {}).get("healthy")]
        summary["agents"] = {
            "total": len(agents),
            "available": len(available),
            "available_names": [agent.get("name") for agent in available],
            "missing": [agent.get("name") for agent in agents if not (agent.get("health") or {}).get("healthy")],
        }
    except Exception as exc:
        summary["agents"] = {"state": "error", "message": redact(str(exc))[:160]}

    try:
        registry = _load("tools.registry").inventory()
        installed = [tool for tool in registry if tool.get("state") == "installed"]
        summary["tools"] = {"catalog": len(registry), "installed": len(installed)}
    except Exception as exc:
        summary["tools"] = {"state": "error", "message": redact(str(exc))[:160]}

    try:
        host = _load("tools.hostscan").scan_host_tools(persist=False, use_cache=False)
        summary["host_tools"] = {
            "path_executables": (host.get("counts") or {}).get("path_executables", 0),
            "discovered": (host.get("counts") or {}).get("discovered", 0),
            "new_since_last_scan": len(host.get("new_since_last_scan") or []),
        }
    except Exception as exc:
        summary["host_tools"] = {"state": "error", "message": redact(str(exc))[:160]}

    try:
        gguf = _load("models.gguf").status(settings)
        files = gguf.get("files") or []
        summary["gguf"] = {
            "state": gguf.get("state"),
            "files": len(files),
            "valid": sum(1 for item in files if item.get("valid")),
            "names": [item.get("name") for item in files],
            "directories": gguf.get("directories") or [],
            "engine": (gguf.get("engine") or {}).get("state"),
        }
    except Exception as exc:
        summary["gguf"] = {"state": "error", "message": redact(str(exc))[:160]}

    try:
        runtime = _load("models.manager").runtime_status()
        summary["ollama"] = {
            "installed": bool(runtime.get("installed")),
            "api_state": runtime.get("api_state"),
            "models": len(runtime.get("models") or []),
            "server": (runtime.get("server") or {}).get("state"),
        }
    except Exception as exc:
        summary["ollama"] = {"state": "error", "message": redact(str(exc))[:160]}

    try:
        deps = _load("dependencies").inventory()
        counts = deps.get("counts") or {}
        summary["dependencies"] = {
            "installed": counts.get("installed", 0),
            "total": counts.get("total", 0),
            "missing": len(deps.get("missing") or []),
        }
    except Exception as exc:
        summary["dependencies"] = {"state": "error", "message": redact(str(exc))[:160]}

    return summary


def _query_flag(query: dict[str, list[str]], key: str) -> bool:
    """True when the caller asked for a forced refresh (``?fresh=1``)."""
    return (query.get(key) or ["0"])[0].strip().lower() in {"1", "true", "yes", "on"}


def _invalidate_probe_lookups() -> None:
    """Clear the low-level PATH/executable lookups behind aggregate probes.

    ``clear_probe_caches`` is used when a full fresh pass is needed. A targeted
    ``?fresh=1`` refresh on a single end-point must also clear these caches;
    otherwise the aggregate result is rebuilt from the same stale executable
    lookups and appears fresh without being fresh.
    """
    _SAFE_DIRS_CACHE.clear()
    _EXECUTABLE_LOOKUP_CACHE.clear()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def sanitize(text: str) -> str:
    """Make terminal output safe for display and storage."""
    text = ANSI_RE.sub("", text)
    text = CONTROL_RE.sub("", text)
    text = BIDI_RE.sub("[BIDI]", text)
    return text.replace("\r", "")


def redact(text: str) -> str:
    cleaned = sanitize(text)
    cleaned = REDACTION_RE.sub(lambda m: m.group(1) + "[REDACTED]", cleaned)
    try:
        cleaned = _load("providers.keys").redact_secrets(cleaned)
    except Exception:
        pass
    return cleaned


def _redact_payload(value: Any, _depth: int = 0) -> Any:
    """Recursively redact string values inside audit/telemetry payloads."""
    if _depth > 8:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {str(k): _redact_payload(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_payload(v, _depth + 1) for v in value]
    if isinstance(value, tuple):
        return [_redact_payload(v, _depth + 1) for v in value]
    return value


def sanitize_pty(text: str) -> str:
    """Preserve only harmless terminal CSI controls for the local PTY renderer.

    SGR/cursor/erase controls are kept for terminal presentation; OSC, device
    control strings, and unknown escapes are removed so PTY output cannot set a
    title, open a hyperlink, copy clipboard data, or inject terminal commands.
    """
    allowed_finals = set("mABCDEFGHfJKsuUlG@`hrPXLM")
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char != "\x1b":
            if char in "\n\r\t\b" or ord(char) >= 0x20:
                out.append(char)
            i += 1
            continue
        if i + 1 >= len(text):
            break
        kind = text[i + 1]
        if kind == "[":
            end = i + 2
            while end < len(text) and not ("@" <= text[end] <= "~"):
                end += 1
            if end < len(text) and text[end] in allowed_finals:
                out.append(text[i:end + 1])
            i = end + 1
        elif kind == "]":
            # OSC ends at BEL or ST; neither payload nor terminator is kept.
            end = i + 2
            while end < len(text):
                if text[end] == "\x07":
                    end += 1; break
                if text[end] == "\x1b" and end + 1 < len(text) and text[end + 1] == "\\":
                    end += 2; break
                end += 1
            i = end
        else:
            i += 2
    return BIDI_RE.sub("[BIDI]", REDACTION_RE.sub(lambda m: m.group(1) + "[REDACTED]", "".join(out))).replace("\x00", "")


def safe_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def xdg_dir(env_name: str, fallback: Path) -> Path:
    raw = os.environ.get(env_name)
    return Path(raw).expanduser() if raw else fallback


def data_root() -> Path:
    override = os.environ.get("VORTEX_DATA_DIR")
    if override:
        root = Path(override).expanduser()
    elif os.getuid() == 0:
        # Never infer an invoking sudo user's state directory. Opening that
        # user's WAL database as UID 0 can leave root-owned sidecars and lock
        # the application out. Privileged mutations use the narrow sudo broker
        # while Vortex Terminal itself remains the invoking user.
        root = Path(pwd.getpwuid(0).pw_dir) / ".local" / "share" / "vortex"
    else:
        root = xdg_dir("XDG_DATA_HOME", Path.home() / ".local" / "share") / "vortex"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        root.chmod(0o700)
    except OSError:
        pass
    return root


def config_root() -> Path:
    override = os.environ.get("VORTEX_CONFIG_DIR")
    if override:
        root = Path(override).expanduser()
    elif os.getuid() == 0:
        root = Path(pwd.getpwuid(0).pw_dir) / ".config" / "vortex"
    else:
        root = xdg_dir("XDG_CONFIG_HOME", Path.home() / ".config") / "vortex"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        root.chmod(0o700)
    except OSError:
        pass
    return root


def secure_path(path: Path) -> Path:
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def runtime_root() -> Path:
    override = os.environ.get("VORTEX_RUNTIME_DIR")
    if override:
        root = Path(override).expanduser()
    else:
        base = data_root() / "runtime" if os.getuid() == 0 else Path(os.environ.get("XDG_RUNTIME_DIR", str(data_root() / "runtime"))).expanduser()
        root = base / "vortex"
    root = _secure_runtime_dir(root)
    return root


def process_identity(pid: int | None = None) -> dict[str, Any]:
    """Identify a process by pid *and* kernel start time.

    A pid alone is not an identity: pids are recycled, so a row stamped with a
    bare pid could be mistaken for a live owner long after the real owner died.
    The start time from ``/proc/<pid>/stat`` (field 22, clock ticks since boot)
    disambiguates a reused pid. ``start_ticks`` is ``None`` when /proc is not
    readable; callers then fall back to plain pid liveness.
    """
    pid = os.getpid() if pid is None else int(pid)
    identity: dict[str, Any] = {"pid": pid, "start_ticks": None}
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            raw = handle.read(4096)
        # ``comm`` may contain spaces or parentheses, so split after the last ')'.
        fields = raw[raw.rfind(b")") + 2:].split()
        identity["state"] = fields[0].decode("ascii", "replace")
        identity["start_ticks"] = int(fields[19])
    except (OSError, ValueError, IndexError, UnicodeDecodeError):
        pass
    return identity


def process_alive(identity: Any) -> bool:
    """True when the process described by ``process_identity()`` still runs.

    Zombies and pids that have been recycled by an unrelated process count as
    dead. Malformed identities count as dead so that a corrupt row can never
    keep an operation alive forever.
    """
    if not isinstance(identity, dict):
        return False
    pid = identity.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # exists, but belongs to another user; still a live process
    except OSError:
        return False
    current = process_identity(pid)
    if current.get("state") in ("Z", "X", "x"):
        return False
    expected = identity.get("start_ticks")
    if isinstance(expected, int) and not isinstance(expected, bool) and isinstance(current.get("start_ticks"), int):
        return current["start_ticks"] == expected
    return True


MIN_SIDECAR_TOKEN_LENGTH = 32
MAX_SIDECAR_TOKEN_LENGTH = 256
AUTH_RATE_MAX_CRED_FAILURES = 10
AUTH_RATE_MAX_UNAUTH_REQUESTS = 30
AUTH_RATE_WINDOW_SECONDS = 60.0
AUTH_RATE_LOCKOUT_SECONDS = 120.0
AUTH_RATE_MAX_CLIENTS = 4096
RUNTIME_METADATA_FILE = "sidecar.json"
RUNTIME_TOKEN_FILE = "sidecar.token"


def generate_sidecar_token() -> str:
    """Generate a CSPRNG capability token with 256 bits of entropy."""
    return secrets.token_urlsafe(32)


def validate_sidecar_token(token: str | None) -> str:
    """Validate that a sidecar capability token meets mandatory policy."""
    if not isinstance(token, str):
        raise ValueError(f"sidecar capability token must be a string of at least {MIN_SIDECAR_TOKEN_LENGTH} characters")
    if len(token) < MIN_SIDECAR_TOKEN_LENGTH or len(token) > MAX_SIDECAR_TOKEN_LENGTH:
        raise ValueError(f"sidecar capability token must be between {MIN_SIDECAR_TOKEN_LENGTH} and {MAX_SIDECAR_TOKEN_LENGTH} characters")
    if any(ord(char) <= 0x20 or ord(char) == 0x7f for char in token):
        raise ValueError("sidecar capability token must not contain whitespace or control characters")
    return token


def token_fingerprint(token: str | None) -> str | None:
    """Non-secret stable identifier for auditing/metadata (never the token)."""
    if not isinstance(token, str) or not token:
        return None
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def read_sidecar_token_from_stdin() -> str:
    """Read a bounded capability token from stdin to avoid /proc/<pid>/environ."""
    raw = sys.stdin.buffer.read(MAX_SIDECAR_TOKEN_LENGTH + 64)
    if len(raw) > MAX_SIDECAR_TOKEN_LENGTH + 63:
        raise ValueError("capability token on stdin exceeds the allowed size")
    try:
        token = raw.decode("utf-8").strip("\r\n")
    except UnicodeDecodeError as exc:
        raise ValueError("capability token on stdin is not valid UTF-8") from exc
    return validate_sidecar_token(token)


def _secure_runtime_dir(path: Path) -> Path:
    """Ensure the runtime directory is a real, owner-only 0o700 directory."""
    if path.is_symlink():
        raise PermissionError("runtime directory must not be a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    details = path.lstat()
    if not stat.S_ISDIR(details.st_mode) or stat.S_ISLNK(details.st_mode):
        raise PermissionError("runtime directory is not a regular directory")
    if details.st_uid != os.geteuid():
        raise PermissionError("runtime directory is not owned by the current user")
    if stat.S_IMODE(details.st_mode) & 0o077:
        raise PermissionError("runtime directory permissions must be owner-only (0700)")
    return path


def _validate_tls_file(raw_path: str | None, *, label: str, require_private_mode: bool = False) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"{label} path is required")
    path = Path(raw_path).expanduser()
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symlink")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"{label} could not be opened safely: {exc.strerror or exc}") from exc
    try:
        details = os.fstat(fd)
        if not stat.S_ISREG(details.st_mode):
            raise ValueError(f"{label} must be a regular file")
        if details.st_uid not in {os.geteuid(), 0}:
            raise ValueError(f"{label} must be owned by the current user or root")
        if require_private_mode and (stat.S_IMODE(details.st_mode) & 0o077):
            raise ValueError(f"{label} permissions are too permissive; restrict to owner-only (0600)")
    finally:
        os.close(fd)
    return path.resolve(strict=True)


def build_tls_context(tls_cert: str, tls_key: str) -> ssl.SSLContext:
    """Build a hardened TLSv1.2+ server SSLContext from validated cert/key files."""
    cert_path = _validate_tls_file(tls_cert, label="TLS certificate", require_private_mode=False)
    key_path = _validate_tls_file(tls_key, label="TLS private key", require_private_mode=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if hasattr(ssl, "OP_NO_COMPRESSION"):
        context.options |= ssl.OP_NO_COMPRESSION
    if hasattr(ssl, "OP_CIPHER_SERVER_PREFERENCE"):
        context.options |= ssl.OP_CIPHER_SERVER_PREFERENCE
    context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return context


class AuthRateLimiter:
    """Bounded per-client sliding-window rate limiter for authentication attempts."""

    def __init__(
        self,
        *,
        max_cred_failures: int = AUTH_RATE_MAX_CRED_FAILURES,
        max_unauth_requests: int = AUTH_RATE_MAX_UNAUTH_REQUESTS,
        window_seconds: float = AUTH_RATE_WINDOW_SECONDS,
        lockout_seconds: float = AUTH_RATE_LOCKOUT_SECONDS,
        max_clients: int = AUTH_RATE_MAX_CLIENTS,
    ) -> None:
        self.max_cred_failures = max(1, int(max_cred_failures))
        self.max_unauth_requests = max(1, int(max_unauth_requests))
        self.window_seconds = max(1.0, float(window_seconds))
        self.lockout_seconds = max(1.0, float(lockout_seconds))
        self.max_clients = max(16, int(max_clients))
        self._lock = threading.Lock()
        self._cred_failures: dict[str, list[float]] = {}
        self._unauth_hits: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def _prune_map(self, mapping: dict[str, list[float]], now: float) -> None:
        cutoff = now - self.window_seconds
        expired = [key for key, times in mapping.items() if not times or times[-1] <= cutoff]
        for key in expired:
            mapping.pop(key, None)
        while len(mapping) >= self.max_clients:
            oldest_key = min(mapping, key=lambda key: mapping[key][-1] if mapping[key] else 0.0)
            mapping.pop(oldest_key, None)

    def check(self, client_ip: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        key = str(client_ip or "unknown")[:128]
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(key)
            if until is None:
                return True, 0
            if until <= now:
                self._locked_until.pop(key, None)
                return True, 0
            return False, max(1, int(until - now) + 1)

    def record_failure(self, client_ip: str, *, credential_supplied: bool) -> tuple[bool, int, int]:
        """Record an auth failure. Returns (locked_now, retry_after, failure_count)."""
        key = str(client_ip or "unknown")[:128]
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            until = self._locked_until.get(key)
            if until is not None and until > now:
                return True, max(1, int(until - now) + 1), len(self._cred_failures.get(key, []))
            if until is not None:
                self._locked_until.pop(key, None)
            target_map = self._cred_failures if credential_supplied else self._unauth_hits
            limit = self.max_cred_failures if credential_supplied else self.max_unauth_requests
            self._prune_map(target_map, now)
            hits = [stamp for stamp in target_map.get(key, []) if stamp > cutoff]
            hits.append(now)
            target_map[key] = hits
            if len(hits) >= limit:
                if len(self._locked_until) >= self.max_clients:
                    oldest_lock = min(self._locked_until, key=lambda k: self._locked_until[k])
                    self._locked_until.pop(oldest_lock, None)
                self._locked_until[key] = now + self.lockout_seconds
                return True, max(1, int(self.lockout_seconds)), len(hits)
            return False, 0, len(hits)

    def record_success(self, client_ip: str) -> None:
        key = str(client_ip or "unknown")[:128]
        with self._lock:
            self._cred_failures.pop(key, None)
            self._unauth_hits.pop(key, None)
            self._locked_until.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._cred_failures.clear()
            self._unauth_hits.clear()
            self._locked_until.clear()


def write_runtime_metadata(
    host: str,
    port: int,
    token: str,
    *,
    scheme: str = "http",
    tls: bool = False,
    runtime_dir: Path | None = None,
) -> Path:
    """Persist owner-only runtime metadata separately from the capability token."""
    validated_token = validate_sidecar_token(token)
    root = _secure_runtime_dir(runtime_dir if runtime_dir is not None else runtime_root())
    token_path = root / RUNTIME_TOKEN_FILE
    if token_path.is_symlink():
        raise PermissionError("runtime token path must not be a symlink")
    atomic_write(token_path, validated_token + "\n", mode=0o600)
    meta_path = root / RUNTIME_METADATA_FILE
    if meta_path.is_symlink():
        raise PermissionError("runtime metadata path must not be a symlink")
    metadata = {
        "pid": os.getpid(),
        "host": host,
        "port": port,
        "scheme": "https" if tls or scheme == "https" else "http",
        "tls": bool(tls),
        "auth_required": True,
        "token_fingerprint": token_fingerprint(validated_token),
        "token_file": RUNTIME_TOKEN_FILE,
        "created_at": now_iso(),
    }
    atomic_write(meta_path, canonical(metadata), mode=0o600)
    return meta_path


def remove_runtime_metadata(runtime_file: Path | None) -> None:
    """Remove sidecar.json and sidecar.token only if owned by this process."""
    if runtime_file is None:
        return
    try:
        data = json.loads(read_owner_text(runtime_file, max_bytes=16 * 1024))
        if isinstance(data, dict) and data.get("pid") != os.getpid():
            return
    except (OSError, ValueError):
        return
    token_file = runtime_file.parent / RUNTIME_TOKEN_FILE
    for target in (runtime_file, token_file):
        try:
            if not target.is_symlink():
                target.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def read_os_release() -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                result[key] = value.strip().strip('"')
    except OSError:
        pass
    return result


def _is_user_writable_directory(path: Path, st: os.stat_result | None = None) -> bool:
    st = st or path.stat()
    mode = stat.S_IMODE(st.st_mode)
    return bool(mode & 0o022) or (os.getuid() != 0 and st.st_uid == os.getuid() and bool(mode & 0o200))


def _compute_safe_dirs(raw_path: str) -> tuple[list[str], list[str]]:
    safe: list[str] = []
    rejected: list[str] = []
    for raw in raw_path.split(os.pathsep):
        directory = raw or "."
        try:
            resolved = Path(directory).expanduser().resolve(strict=True)
            st = resolved.stat()
            if not resolved.is_dir() or _is_user_writable_directory(resolved, st):
                rejected.append(str(resolved))
            else:
                safe.append(str(resolved))
        except OSError:
            rejected.append(directory)
    return safe, rejected


def _safe_executable_dirs() -> tuple[list[str], list[str]]:
    """Return PATH directories safe for managed plans and rejected entries.

    An empty PATH component means the current directory and is deliberately
    never accepted for managed execution. User-writable directories are also
    excluded to reduce PATH replacement risk. The result is cached briefly
    because aggregate inventory requests cause many probes in one request.
    """
    raw_path = os.environ.get("PATH") or CONTROLLED_PATH
    return _SAFE_DIRS_CACHE.get(raw_path, lambda: _compute_safe_dirs(raw_path))


_WELL_KNOWN_CONTAINER_BINS = {
    "docker": ("/usr/bin/docker", "/usr/local/bin/docker", "/bin/docker"),
    "podman": ("/usr/bin/podman", "/usr/local/bin/podman", "/bin/podman"),
}


def _well_known_container_binary(name: str) -> str | None:
    """Return a distro-packaged docker/podman path even when PATH is unsafe or incomplete.

    Operators commonly install Podman at ``/usr/bin/podman`` while a user-writable
    PATH hides it from ``shutil.which``. World/group-writable or set-ID *files*
    are still refused. A group-writable parent is reported later by
    ``probe_executable`` and does not hide the runtime.
    """
    for candidate in _WELL_KNOWN_CONTAINER_BINS.get(name, ()):
        try:
            real = Path(candidate).resolve(strict=True)
            st = real.stat()
            mode = stat.S_IMODE(st.st_mode)
            if real.name != name or not stat.S_ISREG(st.st_mode) or not (mode & 0o111) or (mode & 0o022):
                continue
            if st.st_mode & (stat.S_ISUID | stat.S_ISGID):
                continue
            if not os.access(real, os.X_OK):
                continue
            return str(real)
        except OSError:
            continue
    return None


def _resolve_executable_lookup(name: str) -> dict[str, str]:
    if not name or "\x00" in name or (not os.path.isabs(name) and os.sep in name):
        return {"status": "invalid"}
    if os.path.isabs(name):
        return {"status": "found", "path": name}
    safe_dirs, rejected_dirs = _safe_executable_dirs()
    found = shutil.which(name, path=os.pathsep.join(safe_dirs)) if safe_dirs else None
    if found:
        return {"status": "found", "path": found}
    well_known = _well_known_container_binary(name)
    if well_known:
        return {"status": "found", "path": well_known}
    # Distinguish absence from a tool that only exists in an unsafe PATH
    # location; callers must not silently execute the latter.
    unsafe_found = shutil.which(name)
    if unsafe_found and rejected_dirs:
        return {"status": "unsafe", "path": unsafe_found}
    return {"status": "absent"}


def _copy_identity(item: dict[str, Any]) -> dict[str, Any]:
    """Copy a cached aggregate identity so callers never share mutable state."""
    copied = dict(item)
    flags = copied.get("security_flags")
    if isinstance(flags, list):
        copied["security_flags"] = list(flags)
    return copied


def probe_executable(name: str, *, include_version: bool = True) -> dict[str, Any]:
    """Return the executable's factual identity and optionally invoke its version probe.

    Aggregate inventory endpoints pass ``include_version=False`` so listing tools
    cannot synchronously launch an arbitrary number of third-party processes.
    Planning and execution callers retain the default and therefore keep the
    version evidence that is useful for an individual command identity.
    """
    lookup_key = ("lookup", name, os.environ.get("PATH"))
    lookup = _EXECUTABLE_LOOKUP_CACHE.get(lookup_key, lambda: _resolve_executable_lookup(name))
    status = lookup.get("status") or "absent"
    if status == "invalid":
        return {"name": name, "state": "blocked", "path": None, "version": None, "security_flags": ["invalid-executable-name"]}
    if status == "unsafe":
        return {"name": name, "state": "blocked", "path": lookup.get("path"), "version": None, "security_flags": ["unsafe-path-directory"]}
    if status == "absent":
        return {"name": name, "state": "absent", "path": None, "version": None}
    path = Path(lookup["path"])
    try:
        real = path.resolve(strict=True)
        st = real.stat()
        identity_key = None
        if not include_version:
            identity_key = ("identity", name, st.st_dev, st.st_ino, st.st_size, getattr(st, "st_mtime_ns", st.st_mtime))
            hit, cached_identity = _EXECUTABLE_IDENTITY_CACHE.peek(identity_key)
            if hit and isinstance(cached_identity, dict):
                return _copy_identity(cached_identity)
        mode = stat.S_IMODE(st.st_mode)
        security_flags: list[str] = []
        parent = real.parent
        try:
            if _is_user_writable_directory(parent):
                security_flags.append("writable-parent-directory")
        except OSError:
            security_flags.append("parent-stat-failed")
        if mode & 0o022:
            security_flags.append("writable-by-group-or-other")
        if st.st_mode & (stat.S_ISUID | stat.S_ISGID):
            security_flags.append("setuid-or-setgid")
        # Distro docker/podman often live under a user-writable home or
        # /usr/local tree on developer hosts. Report the flag, but do not
        # treat the runtime as missing when the binary itself is not
        # world/group-writable or set-ID.
        blocking_flags = [
            flag for flag in security_flags
            if not (name in _WELL_KNOWN_CONTAINER_BINS and flag == "writable-parent-directory")
        ]
        sha = hashlib.sha256()
        with real.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                sha.update(chunk)
        item = {
            "name": name,
            "state": "blocked" if blocking_flags else "installed",
            "path": str(real),
            "realpath": str(real),
            "device": st.st_dev,
            "inode": st.st_ino,
            "owner_uid": st.st_uid,
            "mode": oct(mode),
            "size": st.st_size,
            "sha256": sha.hexdigest(),
            "security_flags": security_flags,
            "version": None,
        }
        if identity_key is not None:
            _EXECUTABLE_IDENTITY_CACHE.put(identity_key, _copy_identity(item))
        spec = TOOL_CATALOG.get(name)
        if spec and include_version:
            try:
                env = minimal_env(False)
                proc = subprocess.run([str(real), *spec["probe"]], capture_output=True, text=True, timeout=2, env=env)
                version_line = (proc.stdout or proc.stderr).splitlines()
                item["version"] = redact(version_line[0][:180]) if version_line else "version-unknown"
            except (OSError, subprocess.SubprocessError, UnicodeError):
                item["version"] = "version-unknown"
        return item
    except OSError as exc:
        return {"name": name, "state": "blocked", "path": str(path), "error": str(exc), "version": None}


def trusted_python_runtime() -> dict[str, Any]:
    """Use a verified interpreter, including when launched from an unsafe venv.

    The dependency CLI is stdlib-only. Fall back only to the known system
    interpreter, never an unverified PATH hit or a relaxed trust policy.
    """
    for candidate in dict.fromkeys((sys.executable, "/usr/bin/python3")):
        runtime = probe_executable(candidate, include_version=False)
        if runtime.get("state") == "installed" and runtime.get("realpath"):
            return runtime
    raise PermissionError("the trusted Python runtime is unavailable")


def trusted_privilege_broker() -> dict[str, Any]:
    """Identify the fixed, root-owned sudo broker used by interactive CLI runs.

    General managed executables reject set-ID files. This is the one narrow
    exception: an operator starts foreground ``sudo -v`` themselves, then the
    unprivileged execution manager uses only ``sudo -n --`` for an already
    typed root-required argv. Renderer/HTTP execution never enables this path.
    """
    for candidate in (Path("/usr/bin/sudo"), Path("/bin/sudo")):
        try:
            real = candidate.resolve(strict=True)
            st = real.stat()
            mode = stat.S_IMODE(st.st_mode)
            if real not in {Path("/usr/bin/sudo"), Path("/bin/sudo")}:
                continue
            parent_st = real.parent.stat()
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or mode & 0o022
                    or parent_st.st_uid != 0 or stat.S_IMODE(parent_st.st_mode) & 0o022
                    or not os.access(real, os.X_OK)):
                continue
            sha = hashlib.sha256()
            with real.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    sha.update(chunk)
            return {
                "state": "installed", "realpath": str(real), "device": st.st_dev,
                "inode": st.st_ino, "owner_uid": st.st_uid, "mode": oct(mode),
                "sha256": sha.hexdigest(),
            }
        except OSError:
            continue
    return {"state": "unavailable", "reason": "trusted /usr/bin/sudo was not found"}


_DANGEROUS_ENV_EXACT = frozenset({
    "PATH", "IFS", "CDPATH", "GLOBIGNORE", "FPATH", "ZDOTDIR",
    "ENV", "BASH_ENV", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS",
    "PERL5OPT", "PERL5LIB", "PERLLIB", "RUBYOPT", "RUBYLIB",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "CLASSPATH",
    "GCONV_PATH", "LOCPATH", "NLSPATH", "TMPDIR", "HOSTALIASES",
    "OPENSSL_CONF", "OPENSSL_MODULES", "CURL_HOME", "WGETRC",
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_EXEC_PATH",
    "GIT_PAGER", "PAGER", "EDITOR", "VISUAL", "BROWSER",
    "DBUS_SESSION_BUS_ADDRESS", "VORTEX_SIDECAR_TOKEN",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
})
_DANGEROUS_ENV_PREFIXES = ("LD_", "DYLD_", "PYTHON", "NODE_", "XDG_")


def is_dangerous_env_key(key: str) -> bool:
    """True when an environment variable name can alter loaders, interpreters, or hooks."""
    name = str(key or "")
    if name in _DANGEROUS_ENV_EXACT:
        return True
    return name.startswith(_DANGEROUS_ENV_PREFIXES)


def minimal_env(tty: bool, additions: dict[str, str] | None = None) -> dict[str, str]:
    # Preserve the sidecar's already-selected owner-local state roots so a
    # reviewed CLI launched inside a managed PTY opens the same plan database
    # and can rescan the same running sidecar after dependency installation.
    allowed = {
        "HOME", "USER", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_NUMERIC", "LC_TIME", "PATH",
        "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
        "VORTEX_DATA_DIR", "VORTEX_CONFIG_DIR", "VORTEX_RUNTIME_DIR",
    }
    if tty:
        allowed.add("TERM")
    env = {key: value for key, value in os.environ.items() if key in allowed}
    # Never inherit a user-controlled PATH into a managed child.
    env["PATH"] = CONTROLLED_PATH
    if additions:
        for key, value in additions.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            if is_dangerous_env_key(key):
                continue
            if re.fullmatch(r"[A-Z_][A-Z0-9_]{0,63}", key) and "=" not in value and "\x00" not in value:
                env[key] = value
    return env


def systemd_user_bus_state() -> dict[str, Any]:
    """Probe the current user's real systemd user bus without exposing env output."""
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    bus = runtime / "bus"
    result: dict[str, Any] = {"state": "absent", "socket": str(bus), "probe_exit": None}
    try:
        if not stat.S_ISSOCK(bus.stat().st_mode):
            return result
    except OSError:
        return result
    systemctl = probe_executable("systemctl", include_version=False)
    if systemctl.get("state") != "installed":
        result["state"] = "unavailable"
        return result
    env = minimal_env(False)
    env["XDG_RUNTIME_DIR"] = str(runtime)
    env["DBUS_SESSION_BUS_ADDRESS"] = os.environ.get("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus}")
    try:
        probe = subprocess.run([systemctl["realpath"], "--user", "--no-pager", "is-system-running"], capture_output=True, text=True, timeout=3, env=env)
        result["probe_exit"] = probe.returncode
        error_text = sanitize(probe.stderr or "")
        if "failed to connect to bus" in error_text.lower() or "no medium found" in error_text.lower():
            result["state"] = "unavailable"
            result["error"] = error_text[:240]
        else:
            result["state"] = "available"
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        result["state"] = "unavailable"
        result["error"] = redact(str(exc))[:240]
    return result


def detect_context() -> dict[str, Any]:
    os_release = read_os_release()
    cgroup = "unknown"
    try:
        cgroup = "v2" if "0::/" in Path("/proc/self/cgroup").read_text() else "v1"
    except OSError:
        pass
    container = False
    try:
        marker = Path("/run/systemd/container").read_text().strip()
        container = bool(marker)
    except OSError:
        try:
            container = any(x in Path("/proc/1/cgroup").read_text(errors="ignore").lower() for x in ("docker", "containerd", "kubepods", "lxc"))
        except OSError:
            pass
    systemd = bool(shutil.which("systemctl")) and Path("/run/systemd/system").exists()
    user_bus = systemd_user_bus_state()
    kernel_text = os.uname().release.lower()
    wsl = bool(os.environ.get("WSL_INTEROP")) or "microsoft" in kernel_text
    distro_id = os_release.get("ID", "unknown").lower()
    distro_like = set(os_release.get("ID_LIKE", "").lower().split())
    if distro_id in {"kali", "debian", "linuxmint", "pop"} or "debian" in distro_like or Path("/etc/debian_version").exists():
        support_tier = "linux-debian-family"
    else:
        support_tier = "linux-best-effort"
    if sys.platform != "linux":
        support_tier = "unsupported-non-linux"
    return {
        "distribution": {"id": distro_id, "version_id": os_release.get("VERSION_ID", "unknown"), "pretty_name": os_release.get("PRETTY_NAME", distro_id)},
        "support_tier": support_tier,
        "kernel": os.uname().release,
        "architecture": os.uname().machine,
        "uid": os.getuid(),
        "root": os.getuid() == 0,
        "cwd": str(Path.cwd()),
        "shell": os.environ.get("SHELL", "unknown"),
        "tty": {"stdin": os.isatty(0), "stdout": os.isatty(1), "stderr": os.isatty(2)},
        "ssh": bool(os.environ.get("SSH_CONNECTION")),
        "ssh_tty": bool(os.environ.get("SSH_TTY")),
        "tmux": bool(os.environ.get("TMUX")),
        "container": container,
        "wsl": wsl,
        "virtualization": "container" if container else ("wsl" if wsl else "unknown"),
        "screen": bool(os.environ.get("STY")),
        "confinement": {"flatpak": bool(os.environ.get("FLATPAK_ID")), "snap": bool(os.environ.get("SNAP"))},
        "pid1": shutil.which("ps") and _pid1_name(),
        "systemd": systemd,
        "systemd_context": {"system_bus": "available" if systemd else "unavailable", "user_bus": user_bus},
        "cgroup": cgroup,
        "package_manager": {name: probe_executable(name, include_version=False)["state"] for name in ("apt-get", "apt-cache", "dpkg-query", "dpkg", "apt-mark", "sudo")},
        "model": {"state": "disabled by default", "endpoint": None},
    }


def _pid1_name() -> str:
    try:
        return Path("/proc/1/comm").read_text().strip()
    except OSError:
        return "unknown"


def validate_cwd(raw: str | None) -> Path:
    if raw is not None and not isinstance(raw, str):
        raise ValueError("working directory must be a string")
    candidate = Path(raw or os.getcwd()).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError("working directory does not exist") from exc
    except OSError as exc:
        raise ValueError("working directory is not accessible") from exc
    if not resolved.is_dir():
        raise ValueError("working directory is not a directory")
    return resolved


_SENSITIVE_FILE_RE = re.compile(
    r"(?:^|/)(?:shadow|gshadow|\.env|\.git-credentials|credentials|id_rsa|id_ed25519|id_dsa|id_ecdsa|.*\.(?:pem|p12|pfx|key|pkcs12|keystore|truststore))$",
    re.I,
)
_READABLE_FILE_ROOTS = ("/etc", "/var", "/home", "/root", "/usr", "/opt", "/tmp", "/run")


def safe_file_target(raw: str) -> Path | None:
    """Return a bounded, non-secret read-only file path or None."""
    candidate = Path(raw.strip().strip("\"'")).expanduser()
    if not candidate.is_absolute():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if _SENSITIVE_FILE_RE.search(str(resolved)):
        return None
    for root_text in _READABLE_FILE_ROOTS:
        root = Path(root_text)
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue
    return None


def safe_directory_target(raw: str) -> Path | None:
    candidate = Path(raw.strip().strip("\"'")).expanduser()
    if not candidate.is_absolute():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


def quote_argv(argv: list[str]) -> str:
    import shlex
    # Display escaping is intentionally separate from execution argv. Newlines,
    # tabs, and bidi markers must never reshape a plan card or terminal log.
    safe = [sanitize(x).replace("\n", "\\n").replace("\t", "\\t") for x in argv]
    return " ".join(shlex.quote(x) for x in safe)


class Store:
    def __init__(self, path: Path | None = None):
        self.root = data_root()
        self.db_path = path or (self.root / "vortex.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self._init_db()
        self._tighten_db_permissions()

    def _tighten_db_permissions(self) -> None:
        """Keep database directory (0700) and SQLite main/WAL/SHM/journal files (0600) owner-only."""
        try:
            self.db_path.parent.chmod(0o700)
        except OSError:
            pass
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(self.db_path) + suffix)
            try:
                if candidate.exists() and not candidate.is_symlink():
                    candidate.chmod(0o600)
            except OSError:
                pass

    def _connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def connect(self) -> Any:
        """Yield a database connection and always close it after use.

        ``sqlite3.Connection``'s context manager commits or rolls back but does
        not close the connection.  This explicit wrapper prevents connection
        accumulation in the long-running sidecar and under Python 3.14's
        resource-warning checks.
        """
        conn = self._connection()
        try:
            yield conn
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS plans (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                request TEXT NOT NULL, cwd TEXT NOT NULL, status TEXT NOT NULL,
                risk TEXT NOT NULL, digest TEXT NOT NULL, plan_json TEXT NOT NULL,
                engagement_id TEXT, approval_token TEXT, creator_uid INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, started_at TEXT,
                ended_at TEXT, status TEXT NOT NULL, result_json TEXT NOT NULL,
                FOREIGN KEY(plan_id) REFERENCES plans(id)
            );
            CREATE TABLE IF NOT EXISTS engagements (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                name TEXT NOT NULL, authorization TEXT NOT NULL, targets_json TEXT NOT NULL,
                classes_json TEXT NOT NULL, status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
                at TEXT NOT NULL, event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
                previous_hash TEXT NOT NULL, event_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feedback (
                id TEXT PRIMARY KEY, operation_id TEXT, rating INTEGER, correction TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, shell TEXT NOT NULL,
                cwd TEXT NOT NULL, command_json TEXT NOT NULL, pid INTEGER,
                cols INTEGER NOT NULL, rows INTEGER NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL, ended_at TEXT, last_activity TEXT,
                exit_code INTEGER, signal INTEGER, termination_reason TEXT
            );
            CREATE TABLE IF NOT EXISTS artifacts (
                id TEXT PRIMARY KEY, operation_id TEXT, kind TEXT NOT NULL,
                source_json TEXT NOT NULL, size_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL, parser_json TEXT NOT NULL,
                state TEXT NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS session_events (
                session_id TEXT NOT NULL, seq INTEGER NOT NULL, at TEXT NOT NULL,
                stream TEXT NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY (session_id, seq),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', '1');
            """)
        try:
            from .workspace import ensure_schema
        except ImportError:
            from workspace import ensure_schema
        ensure_schema(self)
        try:
            from .intelligence.storage import ensure_schema as ensure_intelligence_schema
        except ImportError:
            from intelligence.storage import ensure_schema as ensure_intelligence_schema  # type: ignore
        ensure_intelligence_schema(self)

    def reconcile_stale_operations(self) -> int:
        """Close operations that a previous sidecar left mid-flight.

        An operation only advances while the thread that owns it is alive. After
        a crash or restart no such thread exists, so a row left in
        ``started``/``running`` can never reach a terminal state and its task
        stays permanently EXECUTING. This is called by the execution authority
        at startup and marks those rows ``unknown_after_crash`` — an honest
        unknown state, never a fabricated success.

        The store is shared by the desktop sidecar and every ``vortex`` CLI
        process, so "no thread in this process" does not mean "no owner". Each
        operation carries the ``authority`` identity (pid + kernel start time)
        of the process that started it; rows whose owner is still running are
        left untouched. Only rows with a dead, recycled, or missing owner are
        closed. Rows written before ownership stamping have no ``authority``
        and are treated as abandoned, exactly as before.
        """
        stale = 0
        live = 0
        with self.lock, self.connect() as db:
            rows = db.execute("SELECT id, result_json FROM operations WHERE status IN ('started','running')").fetchall()
            for row in rows:
                try:
                    operation = json.loads(row["result_json"])
                except (TypeError, ValueError):
                    operation = {"id": row["id"], "commands": []}
                if not isinstance(operation, dict):
                    operation = {"id": row["id"], "commands": []}
                if process_alive(operation.get("authority")):
                    live += 1
                    continue
                operation["status"] = "unknown_after_crash"
                operation["ended_at"] = operation.get("ended_at") or now_iso()
                operation["termination_reason"] = "sidecar_restart"
                operation["error"] = "The sidecar stopped before this operation reached a terminal state. The real outcome on the host is unknown."
                db.execute(
                    "UPDATE operations SET ended_at=?, status=?, result_json=? WHERE id=?",
                    (operation["ended_at"], "unknown_after_crash", canonical(operation), row["id"]),
                )
                stale += 1
        if stale:
            try:
                self.append_audit("operations_reconciled_after_restart", {"count": stale, "left_running_with_live_owner": live})
            except (OSError, sqlite3.Error):
                pass
        return stale

    def mark_stale_sessions(self) -> None:
        # A sidecar restart cannot prove that an old PTY is still alive. This is
        # called by the session authority at startup, not by every read-only
        # Store client, so a concurrent CLI inspection cannot invalidate a live
        # desktop session.
        with self.lock, self.connect() as db:
            db.execute("UPDATE sessions SET status='unknown_after_crash', termination_reason='sidecar_restart' WHERE status IN ('starting','running')")

    def append_audit(self, event_type: str, payload: dict[str, Any]) -> str:
        safe_payload = _redact_payload(payload if isinstance(payload, dict) else {"value": payload})
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT event_hash FROM audit_events ORDER BY sequence DESC LIMIT 1").fetchone()
            previous = last[0] if last else "0" * 64
            event_id = secrets.token_hex(16)
            at = now_iso()
            body = {"event_id": event_id, "at": at, "event_type": event_type, "payload": safe_payload, "previous_hash": previous}
            event_hash = hashlib.sha256((previous + canonical(body)).encode()).hexdigest()
            db.execute("INSERT INTO audit_events(event_id, at, event_type, payload_json, previous_hash, event_hash) VALUES (?,?,?,?,?,?)", (event_id, at, event_type, canonical(safe_payload), previous, event_hash))
            db.execute("COMMIT")
        self._tighten_db_permissions()
        return event_id

    def verify_audit(self) -> dict[str, Any]:
        previous = "0" * 64
        last_seq = 0
        checked = 0
        hex64 = re.compile(r"^[0-9a-f]{64}$")
        with self.connect() as db:
            rows = db.execute("SELECT * FROM audit_events ORDER BY sequence")
            for row in rows:
                seq = int(row["sequence"])
                if seq <= last_seq:
                    return {"valid": False, "checked": seq, "error": "audit sequence is not strictly increasing"}
                last_seq = seq
                if not hex64.fullmatch(str(row["previous_hash"] or "")) or not hex64.fullmatch(str(row["event_hash"] or "")):
                    return {"valid": False, "checked": seq, "error": "audit hash format is invalid"}
                try:
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError):
                    return {"valid": False, "checked": seq, "error": "audit payload is not valid JSON"}
                body = {"event_id": row["event_id"], "at": row["at"], "event_type": row["event_type"], "payload": payload, "previous_hash": previous}
                expected = hashlib.sha256((previous + canonical(body)).encode()).hexdigest()
                if row["previous_hash"] != previous or row["event_hash"] != expected:
                    return {"valid": False, "checked": seq, "error": "audit hash mismatch"}
                previous = row["event_hash"]
                checked += 1
        return {"valid": True, "checked": checked, "head": previous}

    def save_plan(self, plan: dict[str, Any]) -> None:
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO plans VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (plan["id"], plan["created_at"], plan["expires_at"], plan["request"], plan["cwd"], plan["status"], plan["risk"], plan["digest"], canonical(plan), plan.get("engagement_id"), plan["approval_token"], os.getuid()))
        self.append_audit("plan_created", {"plan_id": plan["id"], "digest": plan["digest"], "status": plan["status"]})

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT id, digest, status, approval_token, plan_json FROM plans WHERE id=?", (plan_id,)).fetchone()
        if not row:
            return None
        plan = json.loads(row["plan_json"])
        if plan.get("id") != row["id"] or plan.get("digest") != row["digest"] or plan.get("approval_token") != row["approval_token"] or plan_digest(plan) != row["digest"]:
            raise sqlite3.IntegrityError("plan integrity mismatch")
        # The normalized JSON is immutable; lifecycle status lives in the
        # relational column so a claimed plan cannot be replayed via stale JSON.
        plan["status"] = row["status"]
        return plan

    def claim_plan(self, plan_id: str) -> tuple[bool, str]:
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM plans WHERE id=?", (plan_id,)).fetchone()
            if not row:
                db.execute("ROLLBACK")
                return False, "not_found"
            if row[0] not in ("planned", "approved"):
                db.execute("ROLLBACK")
                return False, "already_started"
            db.execute("UPDATE plans SET status='approved' WHERE id=?", (plan_id,))
            db.execute("COMMIT")
            return True, "claimed"

    def save_operation(self, operation: dict[str, Any]) -> None:
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO operations VALUES (?,?,?,?,?,?)", (operation["id"], operation["plan_id"], operation.get("started_at"), operation.get("ended_at"), operation["status"], canonical(operation),))

    def update_operation(self, operation: dict[str, Any]) -> None:
        with self.lock, self.connect() as db:
            db.execute("UPDATE operations SET started_at=?, ended_at=?, status=?, result_json=? WHERE id=?", (operation.get("started_at"), operation.get("ended_at"), operation["status"], canonical(operation), operation["id"]))

    def attach_review(self, op_id: str, review: dict[str, Any]) -> bool:
        """Set only ``analysis.local_ai``, in one transaction.

        The review arrives after the operation finished, so writing back a whole
        stale copy could undo a newer change.
        """
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT result_json FROM operations WHERE id=?", (op_id,)).fetchone()
            operation = json.loads(row[0]) if row else {}
            if not isinstance(operation.get("analysis"), dict):
                return False
            operation["analysis"]["local_ai"] = review
            db.execute("UPDATE operations SET result_json=? WHERE id=?", (canonical(operation), op_id))
        return True

    def get_operation(self, op_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT result_json FROM operations WHERE id=?", (op_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def list_history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT result_json FROM operations ORDER BY COALESCE(ended_at, started_at) DESC LIMIT ?", (max(1, min(limit, 200)),)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def save_feedback(self, operation_id: str | None, rating: int, correction: str) -> dict[str, Any]:
        if operation_id and self.get_operation(operation_id) is None:
            raise ValueError("feedback operation was not found")
        item = {"id": secrets.token_hex(16), "operation_id": operation_id, "rating": max(1, min(int(rating), 5)), "correction": correction[:2000], "created_at": now_iso()}
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO feedback(id,operation_id,rating,correction,created_at) VALUES (?,?,?,?,?)", (item["id"], operation_id, item["rating"], item["correction"], item["created_at"]))
        self.append_audit("feedback_recorded", {"feedback_id": item["id"], "operation_id": operation_id, "rating": item["rating"]})
        return item

    def integrity_check(self) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("PRAGMA integrity_check").fetchone()
            result = str(row[0]) if row else "unknown"
        audit = self.verify_audit()
        return {"sqlite": result, "sqlite_valid": result.lower() == "ok", "audit": audit, "valid": result.lower() == "ok" and audit.get("valid", False)}

    def backup(self, destination: str | Path, overwrite: bool = False) -> Path:
        requested = Path(destination).expanduser()
        if not requested.is_absolute():
            requested = Path.cwd() / requested
        if not requested.name:
            raise ValueError("backup filename is required")
        requested.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        parent = requested.parent.resolve(strict=True)
        parent_stat = parent.stat()
        if not parent.is_dir() or (os.getuid() != 0 and parent_stat.st_uid != os.getuid()):
            raise PermissionError("backup parent directory is not operator-owned")
        dest = parent / requested.name
        if dest == self.db_path.resolve():
            raise ValueError("backup destination must differ from the active database")
        self.append_audit("database_backup_requested", {"destination": redact(str(dest))})
        temp: Path | None = None
        try:
            with exclusive_file_lock(dest):
                if os.path.lexists(dest):
                    if dest.is_symlink():
                        raise ValueError("backup destination symlink is not accepted")
                    if not overwrite:
                        raise FileExistsError("backup destination exists; use --force to replace it")
                fd, temp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".backup", dir=str(parent))
                temp = Path(temp_name)
                try:
                    os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
                source = self._connection()
                target: sqlite3.Connection | None = None
                try:
                    target = sqlite3.connect(temp)
                    source.backup(target)
                    target.commit()
                finally:
                    if target is not None:
                        target.close()
                    source.close()
                with temp.open("rb") as handle:
                    os.fsync(handle.fileno())
                os.replace(temp, dest)
                try:
                    os.chmod(dest, 0o600)
                except OSError:
                    pass
                temp = None
                try:
                    directory_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    pass
            return dest
        finally:
            if temp is not None:
                try:
                    temp.unlink()
                except FileNotFoundError:
                    pass

    def save_session_event(self, session_id: str, event: dict[str, Any], keep: int = PTY_PERSISTED_EVENTS) -> None:
        keep = max(1, min(int(keep), PTY_PERSISTED_EVENTS))
        with self.lock, self.connect() as db:
            db.execute("INSERT OR REPLACE INTO session_events(session_id,seq,at,stream,data) VALUES (?,?,?,?,?)", (session_id, event["seq"], event["at"], event.get("stream", "pty"), event.get("data", "")))
            db.execute("DELETE FROM session_events WHERE session_id=? AND seq <= (SELECT MAX(seq)-? FROM session_events WHERE session_id=?)", (session_id, keep, session_id))

    def list_session_events(self, session_id: str, since: int = 0) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT seq,at,stream,data FROM session_events WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?", (session_id, max(0, int(since)), PTY_PERSISTED_EVENTS)).fetchall()
        return [{"seq": row["seq"], "at": row["at"], "stream": row["stream"], "data": row["data"]} for row in rows]

    def prune_session_event_history(self, keep_sessions: int = PTY_REPLAY_SESSIONS) -> int:
        """Keep bounded replay for recent and currently-running PTYs only."""
        keep_sessions = max(1, min(int(keep_sessions), 100))
        with self.lock, self.connect() as db:
            before = db.total_changes
            db.execute(
                "DELETE FROM session_events WHERE session_id NOT IN "
                "(SELECT id FROM sessions ORDER BY started_at DESC LIMIT ?) "
                "AND session_id NOT IN (SELECT id FROM sessions WHERE status IN ('starting','running'))",
                (keep_sessions,),
            )
            return db.total_changes - before

    def prune(self, history_days: int = 90, output_days: int = 30) -> dict[str, Any]:
        history_days = max(1, min(int(history_days), 3650)); output_days = max(1, min(int(output_days), 3650))
        history_cutoff = datetime.fromtimestamp(time.time() - history_days * 86400, tz=timezone.utc).isoformat()
        output_cutoff = datetime.fromtimestamp(time.time() - output_days * 86400, tz=timezone.utc).isoformat()
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            output_rows = db.execute("SELECT id,result_json FROM operations WHERE ended_at IS NOT NULL AND ended_at < ?", (output_cutoff,)).fetchall()
            output_pruned = 0
            for row in output_rows:
                item = json.loads(row["result_json"])
                changed = False
                for command in item.get("commands", []):
                    if command.get("stdout") or command.get("stderr"):
                        command["stdout"] = ""; command["stderr"] = ""; changed = True
                if changed:
                    db.execute("UPDATE operations SET result_json=? WHERE id=?", (canonical(item), row["id"])); output_pruned += 1
            old_ops = [row[0] for row in db.execute("SELECT id FROM operations WHERE COALESCE(ended_at,started_at) < ?", (history_cutoff,)).fetchall()]
            if old_ops:
                db.executemany("DELETE FROM artifacts WHERE operation_id=?", [(item,) for item in old_ops])
                db.executemany("DELETE FROM operations WHERE id=?", [(item,) for item in old_ops])
            db.execute("DELETE FROM plans WHERE id NOT IN (SELECT plan_id FROM operations) AND created_at < ?", (history_cutoff,))
            db.execute("DELETE FROM session_events WHERE at < ?", (history_cutoff,))
            old_sessions = db.execute("SELECT COUNT(*) FROM sessions WHERE COALESCE(ended_at,started_at) < ?", (history_cutoff,)).fetchone()[0]
            db.execute("DELETE FROM sessions WHERE COALESCE(ended_at,started_at) < ?", (history_cutoff,))
            db.execute("COMMIT")
        result = {"history_deleted": len(old_ops), "sessions_deleted": old_sessions, "operation_outputs_redacted": output_pruned, "history_days": history_days, "output_days": output_days}
        try:
            try:
                from .intelligence.storage import prune as prune_intelligence
            except ImportError:
                from intelligence.storage import prune as prune_intelligence  # type: ignore
            result.update(prune_intelligence(self, history_cutoff))
        except Exception:
            pass
        self.append_audit("retention_pruned", result)
        return result

    def save_session(self, session: dict[str, Any]) -> None:
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO sessions(id,name,shell,cwd,command_json,pid,cols,rows,status,started_at,ended_at,last_activity,exit_code,signal,termination_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (session["id"], session["name"], session["shell"], session["cwd"], canonical(session.get("command", [])), session.get("pid"), session["cols"], session["rows"], session["status"], session["started_at"], session.get("ended_at"), session.get("last_activity"), session.get("exit_code"), session.get("signal"), session.get("termination_reason")))

    def update_session(self, session: dict[str, Any]) -> None:
        with self.lock, self.connect() as db:
            db.execute("UPDATE sessions SET name=?, shell=?, cwd=?, command_json=?, pid=?, cols=?, rows=?, status=?, started_at=?, ended_at=?, last_activity=?, exit_code=?, signal=?, termination_reason=? WHERE id=?", (session["name"], session["shell"], session["cwd"], canonical(session.get("command", [])), session.get("pid"), session["cols"], session["rows"], session["status"], session["started_at"], session.get("ended_at"), session.get("last_activity"), session.get("exit_code"), session.get("signal"), session.get("termination_reason"), session["id"]))

    def list_sessions(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM sessions ORDER BY started_at DESC LIMIT 100").fetchall()
        return [{"id": r["id"], "name": r["name"], "shell": r["shell"], "cwd": r["cwd"], "command": json.loads(r["command_json"]), "pid": r["pid"], "cols": r["cols"], "rows": r["rows"], "status": r["status"], "started_at": r["started_at"], "ended_at": r["ended_at"], "last_activity": r["last_activity"], "exit_code": r["exit_code"], "signal": r["signal"], "termination_reason": r["termination_reason"], "execution_surface": "interactive_pty", "isolation_state": "UNSANDBOXED_APPROVED", "pty_isolated": False} for r in rows]

    def get_session_record(self, session_id: str) -> dict[str, Any] | None:
        # Point lookups must not inherit list_sessions()'s UI-oriented 100-row
        # limit; old session IDs still need honest status and replay semantics.
        with self.connect() as db:
            r = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not r:
            return None
        return {"id": r["id"], "name": r["name"], "shell": r["shell"], "cwd": r["cwd"], "command": json.loads(r["command_json"]), "pid": r["pid"], "cols": r["cols"], "rows": r["rows"], "status": r["status"], "started_at": r["started_at"], "ended_at": r["ended_at"], "last_activity": r["last_activity"], "exit_code": r["exit_code"], "signal": r["signal"], "termination_reason": r["termination_reason"], "execution_surface": "interactive_pty", "isolation_state": "UNSANDBOXED_APPROVED", "pty_isolated": False}


    def save_artifact(self, artifact: dict[str, Any], operation_id: str | None = None) -> None:
        with self.lock, self.connect() as db:
            db.execute("INSERT OR REPLACE INTO artifacts(id,operation_id,kind,source_json,size_bytes,sha256,parser_json,state,result_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)", (artifact["artifact_id"], operation_id or artifact.get("operation_id"), artifact.get("kind", "unknown"), canonical(artifact.get("source", {})), artifact.get("size_bytes", 0), artifact.get("sha256", ""), canonical(artifact.get("parser", {})), artifact.get("state", "inconclusive"), canonical(artifact), now_iso()))

    def list_artifacts(self, operation_id: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as db:
            if operation_id:
                rows = db.execute("SELECT result_json FROM artifacts WHERE operation_id=? ORDER BY created_at DESC", (operation_id,)).fetchall()
            else:
                rows = db.execute("SELECT result_json FROM artifacts ORDER BY created_at DESC LIMIT 100").fetchall()
        return [json.loads(row[0]) for row in rows]


    def create_engagement(self, item: dict[str, Any]) -> None:
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO engagements VALUES (?,?,?,?,?,?,?,?)", (item["id"], item["created_at"], item["expires_at"], item["name"], item["authorization"], canonical(item["targets"]), canonical(item["classes"]), item["status"]))
        self.append_audit("engagement_created", {"engagement_id": item["id"], "targets": item["targets"]})

    @staticmethod
    def _engagement_row(r: sqlite3.Row) -> dict[str, Any]:
        return {"id": r["id"], "created_at": r["created_at"], "expires_at": r["expires_at"], "name": r["name"], "authorization": r["authorization"], "targets": json.loads(r["targets_json"]), "classes": json.loads(r["classes_json"]), "status": r["status"]}

    def list_engagements(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM engagements ORDER BY created_at DESC LIMIT 500").fetchall()
        return [self._engagement_row(r) for r in rows]

    def get_engagement(self, engagement_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM engagements WHERE id=?", (engagement_id,)).fetchone()
        return self._engagement_row(row) if row else None

    def close_engagement(self, engagement_id: str) -> bool:
        with self.lock, self.connect() as db:
            cur = db.execute("UPDATE engagements SET status='closed' WHERE id=? AND status='active'", (engagement_id,))
            changed = cur.rowcount > 0
        if changed:
            self.append_audit("engagement_closed", {"engagement_id": engagement_id})
        return changed


class SessionManager:
    """Own Linux PTYs, process groups, live event buffers, and idle cleanup."""

    @staticmethod
    def _env_int(name: str, default: int, lo: int, hi: int) -> int:
        raw = os.environ.get(name, str(default))
        try:
            if isinstance(raw, bool) or not str(raw).lstrip("-").isdigit():
                return default
            return max(lo, min(int(raw), hi))
        except (TypeError, ValueError):
            return default

    def __init__(self, store: Store, idle_seconds: int | None = None, max_sessions: int | None = None):
        self.store = store
        self.store.mark_stale_sessions()
        self.idle_seconds = idle_seconds if idle_seconds is not None else self._env_int("VORTEX_SESSION_IDLE_SECONDS", 1800, 30, 86400)
        self.max_sessions = max_sessions if max_sessions is not None else self._env_int("VORTEX_MAX_SESSIONS", 8, 1, 32)
        self.sessions: dict[str, dict[str, Any]] = {}
        self.events: dict[str, deque[dict[str, Any]]] = {}
        self.reader_done: dict[str, threading.Event] = {}
        self.workers: dict[str, tuple[threading.Thread, threading.Thread]] = {}
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self._reaper = threading.Thread(target=self._reap_idle, name="vortex-session-reaper", daemon=True)
        self._reaper.start()

    @staticmethod
    def _size(value: Any, default: int) -> int:
        if value is None:
            value = default
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise PolicyError("terminal size must be an integer")
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise PolicyError("terminal size must be an integer") from exc
        return max(2, min(value, 500))

    def _abort_startup(self, session_id: str, session: dict[str, Any], pid: int, master: int) -> None:
        """Reap a PTY child if persistence/auditing fails during creation."""
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.close(master)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except (ChildProcessError, OSError):
            pass
        session["status"] = "failed"
        session["termination_reason"] = "startup_error"
        session["ended_at"] = now_iso()
        try:
            self.store.update_session(session)
        except (OSError, sqlite3.Error):
            pass
        with self.lock:
            self.sessions.pop(session_id, None)
            self.events.pop(session_id, None)
            self.reader_done.pop(session_id, None)
            self.workers.pop(session_id, None)

    def _shell_path(self, requested: str | None) -> str:
        value = requested or os.environ.get("SHELL") or "/bin/sh"
        if not isinstance(value, str) or "\x00" in value:
            raise PolicyError("invalid shell")
        # Shells are executable identities, not shell text. Only a real
        # installed executable can become the child argv[0].
        identity = probe_executable(value)
        if identity.get("state") != "installed" or not identity.get("realpath"):
            raise PolicyError("requested shell is unavailable or blocked")
        return identity["realpath"]

    def create(self, name: str | None = None, cwd_raw: str | None = None, shell: str | None = None, cols: Any = 100, rows: Any = 30, command: list[str] | None = None) -> dict[str, Any]:
        cwd = validate_cwd(cwd_raw)
        shell_path = self._shell_path(shell)
        cols_i, rows_i = self._size(cols, 100), self._size(rows, 30)
        argv = command or [shell_path]
        if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
            raise PolicyError("invalid session argv")
        # A relative executable is a program identity, not shell text. Resolve
        # it to a real installed binary exactly like the shell itself; never
        # silently substitute the default shell for a requested command.
        if not os.path.isabs(argv[0]):
            identity = probe_executable(argv[0])
            if identity.get("state") != "installed" or not identity.get("realpath"):
                raise PolicyError("session executable is unavailable or blocked")
            argv[0] = identity["realpath"]
        identity = probe_executable(argv[0])
        if identity.get("state") != "installed":
            raise PolicyError("session executable is unavailable or blocked")
        session_id = secrets.token_hex(16)
        started = now_iso()
        session: dict[str, Any] = {
            "id": session_id, "name": redact(str(name or "local shell"))[:120], "shell": shell_path, "cwd": str(cwd),
            "command": argv, "pid": None, "cols": cols_i, "rows": rows_i, "status": "starting", "started_at": started,
            "ended_at": None, "last_activity": started, "exit_code": None, "signal": None, "termination_reason": None,
            "execution_surface": "interactive_pty", "isolation_state": "UNSANDBOXED_APPROVED", "pty_isolated": False,
        }
        # pty.fork creates a controlling terminal for the child. The child
        # executes immediately with argv/env and never interprets a command
        # string; the parent retains the master for streaming and resize.
        env = minimal_env(True)
        env.setdefault("TERM", "xterm-256color")
        env["COLUMNS"], env["LINES"] = str(cols_i), str(rows_i)
        # The concurrency cap must be enforced atomically with the slot insert,
        # otherwise simultaneous requests can all read a count below the cap and
        # then each fork a PTY past the limit.
        with self.lock:
            running = sum(1 for item in self.list() if item.get("status") == "running")
            if running >= max(1, min(self.max_sessions, 32)):
                raise PolicyError("too many concurrent PTY sessions")
            pid, master = pty.fork()
            if pid == 0:
                try:
                    os.chdir(str(cwd))
                    os.execve(argv[0], argv, env)
                except BaseException as exc:
                    try: os.write(2, (f"Vortex Terminal session exec failed: {exc}\n").encode("utf-8", "replace"))
                    except OSError: pass
                    os._exit(127)
            try:
                os.set_blocking(master, False)
                session["pid"] = pid
                session["status"] = "running"
                session["_pid"] = pid
                session["_master"] = master
                session["_event_seq"] = 0
                self.sessions[session_id] = session
                self.events[session_id] = deque(maxlen=PTY_MEMORY_EVENTS)
                self.reader_done[session_id] = threading.Event()
                self.store.save_session(session)
            except BaseException:
                self._abort_startup(session_id, session, pid, master)
                raise
        try:
            self._resize_fd(master, cols_i, rows_i)
            # An interactive shell must not outlive a failed authority audit.
            self.store.append_audit("session_started", {
                "session_id": session_id, "shell": shell_path, "cwd": str(cwd),
                "execution_surface": "interactive_pty", "isolation_state": "UNSANDBOXED_APPROVED", "pty_isolated": False,
            })
            reader = threading.Thread(target=self._read_loop, args=(session_id,), name=f"vortex-pty-read-{session_id[:6]}", daemon=True)
            waiter = threading.Thread(target=self._wait_loop, args=(session_id,), name=f"vortex-pty-wait-{session_id[:6]}", daemon=True)
            with self.lock:
                self.workers[session_id] = (reader, waiter)
            reader.start()
            waiter.start()
        except BaseException:
            self._abort_startup(session_id, session, pid, master)
            raise
        return self.info(session_id)

    def _resize_fd(self, fd: int, cols: int, rows: int) -> None:
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def _append_event(self, session_id: str, text: str, stream: str = "pty") -> None:
        text = sanitize_pty(text)[:PTY_READ_BYTES]
        if not text:
            return
        with self.lock:
            session = self.sessions.get(session_id)
            if not session:
                return
            session["_event_seq"] += 1
            session["last_activity"] = now_iso()
            event = {"seq": session["_event_seq"], "at": session["last_activity"], "stream": stream, "data": text}
            ring = self.events[session_id]
            ring.append(event)
            total = sum(len(item.get("data") or "") for item in ring)
            while total > PTY_MEMORY_BYTES and ring:
                dropped = ring.popleft()
                total -= len(dropped.get("data") or "")
            self.store.save_session_event(session_id, event)
            self.store.update_session(session)

    def _read_loop(self, session_id: str) -> None:
        try:
            while True:
                with self.lock:
                    session = self.sessions.get(session_id)
                    fd = session.get("_master") if session else None
                if fd is None:
                    return
                try:
                    raw = os.read(fd, PTY_READ_BYTES)
                    if not raw:
                        return
                    self._append_event(session_id, raw.decode("utf-8", errors="replace"))
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        return
                    if exc.errno == errno.EAGAIN:
                        time.sleep(0.02)
                        continue
                    self._append_event(session_id, f"PTY read error: {exc}", "system")
                    return
        finally:
            done = self.reader_done.get(session_id)
            if done:
                done.set()


    def _wait_loop(self, session_id: str) -> None:
        with self.lock:
            session = self.sessions.get(session_id)
            pid = session.get("_pid") if session else None
        if not pid:
            return
        try:
            _, wait_status = os.waitpid(pid, 0)
            returncode = os.waitstatus_to_exitcode(wait_status)
        except ChildProcessError:
            returncode = 255
        reader_done = self.reader_done.get(session_id)
        if reader_done:
            reader_done.wait(timeout=1.0)
        with self.lock:
            session = self.sessions.get(session_id)
            if not session:
                return
            session["ended_at"] = now_iso()
            session["exit_code"] = returncode if returncode >= 0 else None
            session["signal"] = -returncode if returncode < 0 else None
            if session.get("termination_reason") == "cancelled":
                session["status"] = "cancelled"
            elif returncode == 0:
                session["status"] = "succeeded"; session["termination_reason"] = "completed"
            elif returncode < 0:
                session["status"] = "interrupted"; session["termination_reason"] = "signal"
            else:
                session["status"] = "failed"; session["termination_reason"] = "non_zero_exit"
            self.store.update_session(session)
            self._append_event(session_id, f"\n[SESSION {session['status'].upper()}] exit={returncode}\n", "system")
            fd = session.pop("_master", None)
            session.pop("_pid", None)
            self.reader_done.pop(session_id, None)
            if fd is not None:
                try: os.close(fd)
                except OSError: pass
            # Keep audit completion inside the lifecycle lock. Shutdown waits
            # on the same lock, so it cannot remove a test/runtime data root
            # between the terminal state update and its finish event.
            try:
                self.store.append_audit("session_finished", {"session_id": session_id, "status": session["status"], "exit_code": session["exit_code"], "signal": session["signal"]})
            except (OSError, sqlite3.Error):
                pass
            # Completed sessions are durable. Keeping their private process
            # dictionaries and output deques forever would leak memory on every
            # open/close cycle; replay now falls through to the bounded store.
            self.sessions.pop(session_id, None)
            self.events.pop(session_id, None)
            self.workers.pop(session_id, None)
        try:
            self.store.prune_session_event_history()
        except (OSError, sqlite3.Error):
            pass

    def info(self, session_id: str) -> dict[str, Any] | None:
        with self.lock:
            session = self.sessions.get(session_id)
            if session:
                return {key: value for key, value in session.items() if not key.startswith("_")}
        return self.store.get_session_record(session_id)

    def list(self) -> list[dict[str, Any]]:
        persisted = {item["id"]: item for item in self.store.list_sessions()}
        with self.lock:
            for session_id in list(self.sessions):
                item = self.info(session_id)
                if item: persisted[session_id] = item
        return sorted(persisted.values(), key=lambda x: x.get("started_at") or "", reverse=True)[:100]

    def events_since(self, session_id: str, since: Any = 0) -> dict[str, Any]:
        if since is None:
            since = 0
        if isinstance(since, bool) or not isinstance(since, (int, str)):
            raise PolicyError("since must be an integer")
        try:
            since_i = int(since)
        except (TypeError, ValueError) as exc:
            raise PolicyError("since must be an integer") from exc
        if since_i < 0:
            raise PolicyError("since must be >= 0")
        with self.lock:
            if session_id not in self.sessions:
                record = self.store.get_session_record(session_id)
                events = self.store.list_session_events(session_id, since_i) if record else []
                return {"session": record, "events": events, "next_seq": events[-1]["seq"] if events else since_i, "replay": True} if record else {"session": None, "events": [], "next_seq": 0, "replay": False}
            session = self.sessions[session_id]
            buffered = self.events[session_id]
            replay = bool(buffered and since_i < buffered[0]["seq"] - 1)
            events = self.store.list_session_events(session_id, since_i) if replay else [event for event in buffered if event["seq"] > since_i]
            return {"session": self.info(session_id), "events": events, "next_seq": session["_event_seq"], "replay": replay}

    def write(self, session_id: str, data: str) -> dict[str, Any]:
        if not isinstance(data, str) or len(data) > 65536 or "\x00" in data:
            raise PolicyError("session input must be text under 64 KiB")
        with self.lock:
            session = self.sessions.get(session_id)
            if not session or session.get("status") != "running" or session.get("_master") is None:
                raise PolicyError("session is not running")
            try:
                os.write(session["_master"], data.encode("utf-8"))
            except OSError as exc:
                raise PolicyError(f"session input failed: {exc}") from exc
            session["last_activity"] = now_iso()
            self.store.update_session(session)
            return self.info(session_id)  # type: ignore[return-value]

    def resize(self, session_id: str, cols: Any, rows: Any) -> dict[str, Any]:
        cols_i, rows_i = self._size(cols, 100), self._size(rows, 30)
        with self.lock:
            session = self.sessions.get(session_id)
            if not session or session.get("_master") is None:
                raise PolicyError("session is not available")
            self._resize_fd(session["_master"], cols_i, rows_i)
            session["cols"], session["rows"] = cols_i, rows_i
            self.store.update_session(session)
            return self.info(session_id)  # type: ignore[return-value]

    def kill(self, session_id: str) -> bool:
        with self.lock:
            session = self.sessions.get(session_id)
            if not session or session.get("status") != "running":
                return False
            session["termination_reason"] = "cancelled"
            pid = session.get("_pid") or session.get("pid")
            if pid:
                try: os.killpg(pid, signal.SIGINT)
                except ProcessLookupError: pass
            self.store.update_session(session)
        # Interactive shells commonly handle SIGINT as an input event instead
        # of exiting. Escalate the whole session group so kill/idle cleanup never
        # leaves a descendant behind.
        threading.Thread(target=self._escalate_kill, args=(session_id, pid), daemon=True).start()
        return True

    def _escalate_kill(self, session_id: str, pid: int | None) -> None:
        if not pid:
            return
        for sig, delay in ((signal.SIGTERM, 0.4), (signal.SIGKILL, 0.8)):
            time.sleep(delay)
            with self.lock:
                session = self.sessions.get(session_id)
                if not session or session.get("status") != "running":
                    return
            try: os.killpg(pid, sig)
            except ProcessLookupError: return

    def _reap_idle(self) -> None:
        while not self._stop.wait(15):
            cutoff = time.time() - self.idle_seconds
            for item in self.list():
                if item.get("status") != "running":
                    continue
                try: last = datetime.fromisoformat(item["last_activity"]).timestamp()
                except (KeyError, TypeError, ValueError): continue
                if last < cutoff:
                    self.kill(item["id"])
                    self.store.append_audit("session_idle_reaped", {"session_id": item["id"]})

    def shutdown(self) -> None:
        self._stop.set()
        active = [item["id"] for item in self.list() if item.get("status") == "running"]
        for session_id in active:
            self.kill(session_id)
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if not any((self.info(session_id) or {}).get("status") == "running" for session_id in active):
                break
            time.sleep(.05)
        # Wake and join the manager-owned reaper rather than leaving a daemon
        # thread to race test cleanup or interpreter shutdown.
        if self._reaper is not threading.current_thread():
            self._reaper.join(timeout=max(0.0, deadline - time.monotonic()) + 0.5)
        with self.lock:
            workers = [thread for pair in self.workers.values() for thread in pair]
        for thread in workers:
            if thread is not threading.current_thread() and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))


class PolicyError(ValueError):
    pass


class UnsupportedMediaType(ValueError):
    pass


def normalize_target(raw: str) -> str:
    value = raw.strip()
    if not value or any(c in value for c in "\x00\n\r;|&`$()<>\\"):
        raise PolicyError("target contains unsafe characters")
    if value.lower().startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(value)
        if parsed.scheme.lower() not in {"http", "https"} or parsed.hostname is None or parsed.username or parsed.password or parsed.fragment:
            raise PolicyError("URL must have an HTTP(S) host and no credentials or fragment")
        try:
            port = parsed.port
        except ValueError as exc:
            raise PolicyError("URL has an invalid port") from exc
        hostname = parsed.hostname.lower()
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        netloc = hostname + (f":{port}" if port is not None else "")
        return urllib.parse.urlunparse((parsed.scheme.lower(), netloc, parsed.path or "/", "", parsed.query, ""))
    if "/" in value:
        # Validate CIDR with the standard library instead of accepting arbitrary
        # numeric-looking strings or an IPv4 /128.
        try:
            network = ipaddress.ip_network(value, strict=False)
        except ValueError as exc:
            raise PolicyError("invalid IP/CIDR target") from exc
        return str(network)
    try:
        address = ipaddress.ip_address(value)
        return str(address)
    except ValueError:
        pass
    host_value = value.rstrip(".")
    if not HOST_RE.fullmatch(host_value) or ".." in host_value or any(len(label) > 63 or label.startswith("-") or label.endswith("-") for label in host_value.split(".")):
        raise PolicyError("target is not a hostname, IP, or URL")
    return host_value.lower()


def attach_engagement_scope(store: Store, engagement: dict[str, Any] | None) -> dict[str, Any] | None:
    """Merge persisted excluded targets onto an engagement row. Never fabricates scope."""
    if not engagement:
        return None
    item = dict(engagement)
    try:
        with store.connect() as db:
            row = db.execute("SELECT excluded_json FROM engagement_scope WHERE engagement_id=?", (item.get("id"),)).fetchone()
        if row:
            item["excluded_targets"] = json.loads(row["excluded_json"] if "excluded_json" in row.keys() else row[0])
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        item.setdefault("excluded_targets", item.get("excluded_targets") or [])
    item.setdefault("excluded_targets", [])
    return item


def plan_requires_engagement(plan: dict[str, Any]) -> bool:
    """Assessment/SSH/unknown/outbound work needs an engagement. apt/systemd mutations do not."""
    if plan.get("scope", {}).get("targets"):
        return True
    for spec in plan.get("commands") or []:
        adapter = str(spec.get("adapter_id") or "")
        if adapter in {"linux.packages.apt", "linux.systemd.mutate"}:
            continue
        if adapter.startswith("security.") or adapter in {"linux.ssh.connection", "linux.host.tool"}:
            return True
        if str(spec.get("network_class") or "unknown") not in {"no-network", "loopback-only"}:
            return True
    return False


def target_in_engagement(target: str, engagement: dict[str, Any]) -> bool:
    normalized = normalize_target(target)
    parsed_target = urllib.parse.urlparse(normalized)
    raw_t_host = (parsed_target.hostname if parsed_target.scheme else normalized.split("/", 1)[0]).strip().strip("[]").rstrip(".").lower()
    try:
        t_ip = ipaddress.ip_address(raw_t_host)
        if isinstance(t_ip, ipaddress.IPv6Address) and t_ip.ipv4_mapped is not None:
            raw_t_host = str(t_ip.ipv4_mapped)
    except ValueError:
        pass
    target_host = raw_t_host

    def effective_port(parsed: urllib.parse.ParseResult) -> int | None:
        if not parsed.scheme:
            return None
        return parsed.port or (443 if parsed.scheme == "https" else 80)

    for allowed in engagement["targets"]:
        allowed_n = normalize_target(str(allowed))
        if normalized == allowed_n:
            return True
        parsed_allowed = urllib.parse.urlparse(allowed_n)
        raw_a_host = (parsed_allowed.hostname if parsed_allowed.scheme else allowed_n.split("/", 1)[0]).strip().strip("[]").rstrip(".").lower()
        try:
            a_ip = ipaddress.ip_address(raw_a_host)
            if isinstance(a_ip, ipaddress.IPv6Address) and a_ip.ipv4_mapped is not None:
                raw_a_host = str(a_ip.ipv4_mapped)
        except ValueError:
            pass
        allowed_host = raw_a_host

        # A CIDR authorization covers contained IPs and narrower IP networks,
        # including an HTTP(S) URL whose literal host is in that network.
        if not parsed_allowed.scheme and "/" in allowed_n:
            try:
                allowed_network = ipaddress.ip_network(allowed_n, strict=False)
                if not parsed_target.scheme and "/" in normalized:
                    target_network = ipaddress.ip_network(normalized, strict=False)
                    if target_network.subnet_of(allowed_network):
                        return True
                else:
                    target_address = ipaddress.ip_address(str(target_host))
                    if target_address in allowed_network:
                        return True
            except (TypeError, ValueError):
                pass
            continue

        # A bare hostname intentionally authorizes that host, its true DNS
        # subdomains, and any HTTP(S) port. It never authorizes a suffix peer.
        if not parsed_allowed.scheme:
            same_host = target_host == allowed_host
            subdomain = False
            try:
                ipaddress.ip_address(str(allowed_host))
            except ValueError:
                subdomain = bool(target_host and target_host.endswith("." + str(allowed_host)))
            if same_host or subdomain:
                return True
            continue

        # An explicit URL pins scheme, host, and effective port. Its path is an
        # engagement label for that origin rather than a URL-prefix sandbox.
        if not parsed_target.scheme:
            continue
        if (
            parsed_target.scheme == parsed_allowed.scheme
            and target_host == allowed_host
            and effective_port(parsed_target) == effective_port(parsed_allowed)
        ):
            return True
    return False


def command_spec(executable: str, argv: list[str], cwd: Path, *, risk: str = "low", network: str = "no-network", required: str | None = None, scope: list[str] | None = None, explanation: str = "", timeout: int = 30, reject_shell_syntax: bool = True) -> dict[str, Any]:
    if not argv or argv[0] != executable or any("\x00" in arg for arg in argv):
        raise PolicyError("invalid argv")
    if reject_shell_syntax and any(token in arg for arg in argv for token in (";", "&&", "||", "|", ">", "<", "`", "$(")):
        raise PolicyError("shell metacharacters are not permitted in managed argv")
    identity = probe_executable(executable)
    if identity["state"] == "absent":
        state = "unavailable"
    elif identity["state"] == "blocked":
        state = "blocked"
    else:
        state = "ready"
    return {
        "executable": executable,
        "argv": argv,
        "display": redact(quote_argv(argv)),
        "cwd": str(cwd),
        "env_additions": {},
        "stdin_policy": "closed",
        "timeout_seconds": timeout,
        "output_cap_bytes": 512 * 1024,
        "risk": risk,
        "network_class": network,
        "privilege": "user",
        "required_tool": required or executable,
        "tool_state_at_plan": state,
        "executable_identity": identity,
        "scope": scope or [],
        "explanation": explanation,
        "evidence": "redacted stdout/stderr and exit status",
    }


def adapter_command(adapter_id: str, executable: str, argv: list[str], cwd: Path, *, required: str | None = None, scope: list[str] | None = None, explanation: str = "", timeout: int | None = None, privilege: str | None = None) -> dict[str, Any]:
    manifest = ADAPTER_MANIFESTS[adapter_id]
    spec = command_spec(executable, argv, cwd, risk=manifest["risk"], network=manifest["network_class"], required=required or executable, scope=scope, explanation=explanation, timeout=timeout or int(manifest["limits"].get("timeout_seconds", 30)))
    cap = int(manifest["limits"].get("output_cap_bytes") or 512 * 1024)
    spec["output_cap_bytes"] = cap
    spec["adapter_id"] = adapter_id
    spec["adapter_version"] = manifest["version"]
    spec["adapter_limits"] = manifest["limits"]
    spec["privilege"] = privilege or manifest.get("privilege", "user")
    return spec


def safe_git_argv(*args: str) -> list[str]:
    """Build read-only Git argv without hooks, aliases, filters, pagers, or ext-diff.

    Local ``.git/config`` still loads (it is the repository being inspected), so
    every subcommand we invoke is a Git builtin and the matching alias is
    blanked. Combined with ``safe_git_env``, user/system gitconfig cannot inject
    shell aliases, hooks, fsmonitor, ssh helpers, or pager/diff drivers.
    """
    command = next((arg for arg in args if arg and not arg.startswith("-")), "")
    alias_override = ["-c", f"alias.{command}="] if command and re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,32}", command) else []
    return [
        "git", "--no-pager", "--no-replace-objects",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "core.useBuiltinFSMonitor=false",
        "-c", "diff.external=",
        "-c", "diff.tool=",
        "-c", "merge.tool=",
        "-c", "core.sshCommand=",
        "-c", "core.editor=",
        "-c", "sequence.editor=",
        "-c", "gpg.program=",
        "-c", "gpg.ssh.program=",
        "-c", "filter.lfs.smudge=",
        "-c", "filter.lfs.process=",
        "-c", "interactive.diffFilter=",
        "-c", "log.showSignature=false",
        *alias_override,
        *args,
    ]


def safe_git_env() -> dict[str, str]:
    """Ignore user/system Git config so only the inspected repository remains."""
    return {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def git_command(adapter_id: str, cwd: Path, *args: str, explanation: str = "") -> dict[str, Any]:
    spec = adapter_command(adapter_id, "git", safe_git_argv(*args), cwd, required="git", explanation=explanation)
    spec["env_additions"] = safe_git_env()
    return spec


def docker_socket_candidates() -> tuple[Path, ...]:
    return (Path("/var/run/docker.sock"), Path(f"/run/user/{os.getuid()}/docker.sock"))


def local_container_runtime() -> tuple[str, list[str]] | None:
    """Select a local engine without honoring a remote Docker/Podman context.

    The returned argv MUST start with the plain runtime name: command_spec()
    enforces argv[0] == executable, and probe_executable() resolves/validates
    the real binary separately. Returning the resolved binary path here broke
    every machine that actually has a Docker socket with
    PolicyError("invalid argv")."""
    docker = probe_executable("docker")
    if docker.get("state") == "installed":
        for candidate in docker_socket_candidates():
            try:
                resolved = candidate.resolve(strict=True)
                metadata = resolved.stat()
            except OSError:
                continue
            if stat.S_ISSOCK(metadata.st_mode) and metadata.st_uid in {0, os.getuid()}:
                return "docker", ["docker", "--host", f"unix://{resolved}"]
    podman = probe_executable("podman")
    if podman.get("state") == "installed":
        # Explicitly disable Podman's remote mode; local rootless/system storage
        # remains available without contacting a configured SSH/API endpoint.
        return "podman", ["podman", "--remote=false"]
    return None


def parse_package_request(text: str) -> tuple[str, str | None]:
    lower = text.lower()
    if any(char in text for char in "\x00\n\r;|&`$()<>\\"):
        return "", None
    if re.search(r"\b(?:do not|don't|never)\s+(?:install|remove|upgrade)\b", lower):
        return "", None
    operation = next((item for item in ("install", "remove", "upgrade") if re.search(rf"\b{item}\b", lower)), None)
    if not operation:
        return "", None
    if operation == "upgrade":
        return operation, None
    match = re.search(rf"\b{operation}\s+(?:packages?\s+)?([a-z0-9][a-z0-9+.-]*(?::[a-z0-9]+)?)\b", lower)
    package = match.group(1) if match else None
    if package and package.lower() in {"container", "containers", "service", "unit", "process", "processes", "program", "package", "pkg", "snap", "flatpak", "image", "images", "volume", "network", "all", "everything"}:
        # "remove container web" must never become an apt removal of the
        # container binary. Common apt packages such as docker/podman remain
        # valid package operations.
        return "", None
    if package and not PACKAGE_RE.fullmatch(package):
        raise PolicyError("invalid apt package name")
    return operation, package


def apt_lock_state() -> dict[str, Any]:
    locks = ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock", "/var/cache/apt/archives/lock")
    result: dict[str, str] = {}
    for raw_path in locks:
        path = Path(raw_path)
        if not path.exists():
            result[raw_path] = "absent"
            continue
        try:
            fd = os.open(str(path), os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result[raw_path] = "available"
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        except BlockingIOError:
            result[raw_path] = "held"
        except OSError:
            result[raw_path] = "unknown"
    return {"locks": result, "blocked": any(value == "held" for value in result.values()), "unknown": any(value == "unknown" for value in result.values())}


def apt_tools_ready() -> tuple[bool, list[str]]:
    required = ["apt-get", "apt-cache", "dpkg-query", "dpkg"]
    missing = [tool for tool in required if probe_executable(tool)["state"] != "installed"]
    return not missing, missing


def reboot_required_state() -> dict[str, Any]:
    marker = Path("/var/run/reboot-required")
    packages = Path("/var/run/reboot-required.pkgs")
    required = marker.exists()
    return {"required": required, "packages": packages.read_text(encoding="utf-8", errors="replace").splitlines()[:50] if packages.exists() else [], "source": str(marker)}


def _looks_like_fqdn(raw: str) -> bool:
    """A bare domain like target.test is a host, not a systemd unit name."""
    value = str(raw or "").strip().lower()
    if value.endswith(".service") or value.endswith(".socket") or value.endswith(".timer"):
        return False
    return bool(re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}", value))


def parse_service(text: str) -> str | None:
    lower = text.lower()
    def unit_value(raw: str) -> str | None:
        raw = raw.strip()
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", raw):
            return raw if raw.endswith(".service") else raw + ".service"
        return None
    # Explicit "service|unit <name>".
    match = re.search(r"\b(?:service|unit)\s+(?:named\s+)?([A-Za-z0-9][A-Za-z0-9_.@:-]*)(?:\s+(?:service|unit)\b)?", lower)
    if match and match.group(1) not in {"status", "running", "active", "up", "started"}:
        unit = unit_value(match.group(1))
        if unit:
            return unit
    # "<name> service|unit".
    match = re.search(r"\b([A-Za-z0-9][A-Za-z0-9_.@:-]*)\s+(?:service|unit)\b", lower)
    if match:
        unit = unit_value(match.group(1))
        if unit:
            return unit
    # "is|are <name> running|active|up|started", and "check if|whether <name> is ...".
    match = re.search(r"\b(?:is|are|whether)\s+([A-Za-z0-9][A-Za-z0-9_.@:-]*)\s+(?:running|active|up|started)\b", lower)
    if not match:
        match = re.search(r"\bcheck\s+(?:if|whether)\s+([A-Za-z0-9][A-Za-z0-9_.@:-]*)\s+(?:is|are)\s+(?:running|active|up|started)\b", lower)
    if match and not _looks_like_fqdn(match.group(1)):
        unit = unit_value(match.group(1))
        if unit:
            return unit
    # "status|state of <name>".
    match = re.search(r"\b(?:status|state)\s+of\s+(?:the\s+)?([A-Za-z0-9][A-Za-z0-9_.@:-]*)(?:\s+(?:service|unit))?\b", lower)
    if match:
        unit = unit_value(match.group(1))
        if unit:
            return unit
    # "log|logs|journal [for|of] <name>". Container log requests are handled by their own adapter.
    if "container" in text.lower() and re.search(r"\b(?:log|logs|journal)\b", text.lower()):
        return None
    match = re.search(r"\b(?:recent\s+)?(?:log|logs|journal)\s+(?:for|of)\s+(?:the\s+)?([A-Za-z0-9][A-Za-z0-9_.@:-]*)(?:\s+(?:service|unit))?\b", lower)
    if match:
        unit = unit_value(match.group(1))
        if unit and unit.lower() not in {"container", "containers"}:
            return unit
    # "show|read|view|tail [the] <name> logs|journal" (e.g. "show nginx logs").
    # Generic scopes such as system/systemd journal are handled by the dedicated
    # journal branch below; only concrete unit names route to systemd inspect.
    match = re.search(r"\b(?:show|read|view|tail)\s+(?:the\s+)?([A-Za-z0-9][A-Za-z0-9_.@:-]*)\s+(?:log|logs|journal)\b", lower)
    if match:
        unit = unit_value(match.group(1))
        generic = {"system", "systemd", "container", "containers", "application", "app", "boot", "kernel", "auth", "log", "logs", "journal", "all", "services", "service"}
        if unit and unit.lower().rsplit(".", 1)[0] not in generic and not re.search(r"\b(?:system|systemd)\s+logs?\b", lower):
            return unit
    return None


def parse_systemd_mutation(text: str) -> tuple[str, str, bool] | None:
    lower = text.lower()
    match = re.search(r"\b(restart|start|stop|enable|disable)\b", lower)
    if not match:
        return None
    if any(char in text for char in "\x00\n\r;|&`$()<>\\"):
        raise PolicyError("systemd request contains unsafe shell syntax")
    user_mode = bool(re.search(r"(?:--user\b|\buser\s+(?:service|unit)\b)", text, re.I))
    action = match.group(1)
    rest = text[match.end():]
    rest = re.sub(r"--user\b", "", rest, flags=re.I).strip()
    # Allow common phrasings: "restart service nginx", "restart the nginx service",
    # "restart the service named nginx".
    while True:
        stripped = re.sub(r"^(?:the|a|an|service|unit|named)\s+", "", rest, flags=re.I)
        if stripped == rest:
            break
        rest = stripped
    candidate = re.search(r"([A-Za-z0-9][A-Za-z0-9_.@:-]*)", rest)
    if not candidate:
        return None
    raw_unit = candidate.group(1)
    if raw_unit.lower() in {"the", "service", "unit", "process", "processes", "pid", "pids"}:
        return None
    if re.fullmatch(r"\d+", raw_unit):
        return None
    if re.search(r"\b(?:process|pid)\b", rest, re.I) or re.search(r"\b\d{3,}\b", rest):
        return None
    if raw_unit.endswith(".service"):
        unit = raw_unit
    elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", raw_unit):
        unit = raw_unit + ".service"
    else:
        raise PolicyError("invalid systemd unit name; path-like units are not allowed")
    if not UNIT_RE.fullmatch(unit):
        raise PolicyError("invalid systemd unit name")
    return action, unit, user_mode


def plan_digest(plan: dict[str, Any]) -> str:
    return digest({
        "commands": plan.get("commands", []),
        "cwd": plan.get("cwd"),
        "scope": plan.get("scope", {}),
        "policy_version": plan.get("policy_version"),
        "knowledge_version": plan.get("knowledge_version"),
        "source": plan.get("source"),
        "risk": plan.get("risk"),
        "rollback": plan.get("rollback", {}),
        "network_facts": plan.get("network_facts", {}),
        "expires_at": plan.get("expires_at"),
    })


def suggestion_hints(request: str, kind: str, status: str, has_commands: bool) -> list[str]:
    """Return read-only example phrasings when a request was not turned into a
    typed plan. These are guidance only: every hint stays on a reviewed local
    adapter and is never executed automatically."""
    if has_commands or status == "planned":
        return []
    lower = (request or "").lower()
    hints: list[str] = []

    def add(*items: str) -> None:
        for item in items:
            if item and item not in hints and len(hints) < 8:
                hints.append(item)

    if any(word in lower for word in ("log", "journal", "systemd", "service", "unit")):
        add("show system logs", "show running services", "check if nginx is running", "show nginx logs")
    if any(word in lower for word in ("file", "path", "directory", "folder")) or lower.startswith(("cat ", "read ")):
        add("show /etc/os-release", "list files in /var/log", "list files in /usr/share/doc")
    if any(word in lower for word in ("user", "login", "username", "whoami", "who am")):
        add("what user am i", "who is logged in", "show login history")
    if any(word in lower for word in ("host", "machine", "distro", "os release", "release")):
        add("what host is this", "what distro is this", "show /etc/os-release")
    if any(word in lower for word in ("process", "pid", "kill", "sleep", "task")):
        add("show processes", "show process tree", "show process 1")
    if any(word in lower for word in ("network", "socket", "port", "interface", "route", "listening")):
        add("show listening ports", "show ip address", "show route table")
    if any(word in lower for word in ("memory", "ram", "cpu", "load", "health", "uptime", "disk", "space", "storage")):
        add("show system health", "show disk usage", "show memory", "show uptime")
    if any(word in lower for word in ("install", "package", "apt", "dependency", "tool")):
        add("list installed packages")
    if any(word in lower for word in ("container", "docker", "podman")):
        add("docker ps", "inspect docker containers")
    if any(word in lower for word in ("git", "commit", "repo", "branch", "diff")):
        add("git status", "show git remotes", "show recent commits")
    if any(word in lower for word in ("ssh", "connect", "connectivity", "alias") or "connect" in lower) and "install" not in lower:
        add("show ssh configuration for <host alias>")
    if not hints:
        add("show system health", "show listening ports", "show running services", "list files in /var/log", "show disk usage", "show processes")
    return hints[:6]



def build_plan(store: Store, request: str, cwd_raw: str | None = None, engagement_id: str | None = None, offline: bool = False) -> dict[str, Any]:
    request = (request or "").strip()
    if not request:
        raise ValueError("request is required")
    if len(request) > 8000:
        raise ValueError("request is too long")
    cwd = validate_cwd(cwd_raw)
    lower = request.lower()
    try:
        _sigit = _load("tools.sigit")
        sigit_slug = _sigit.classify_sigit_request(lower)
    except Exception:
        _sigit = None
        sigit_slug = None
    specs: list[dict[str, Any]] = []
    notes: list[str] = []
    missing: list[str] = []
    kind = "plan"
    risk = "low"
    authorization = "local diagnostic capability"
    rollback: dict[str, Any] = {"available": False, "advice": "No automatic rollback metadata is available for this plan."}
    network_facts: dict[str, Any] = {}
    engagement = store.get_engagement(engagement_id) if engagement_id else None
    closed_engagement = False
    unknown_engagement = bool(engagement_id) and engagement is None
    if engagement:
        expired = False
        try:
            expired = time.time() > datetime.fromisoformat(str(engagement.get("expires_at"))).timestamp()
        except (TypeError, ValueError):
            expired = True
        if engagement.get("status") != "active" or expired:
            closed_engagement = True
            engagement = None
        else:
            engagement = attach_engagement_scope(store, engagement)
    bound_engagement_id = engagement["id"] if engagement else None

    # "open ports" is an adjective phrase ("scan for open ports", "show open
    # ports") in read-only queries; only a bare mutation verb + ports
    # ("open port 8080", "block ports") is a system mutation.
    _read_only_open_ports_query = re.search(
        r"\b(?:scan|check|show|list|find|detect|see|view|display|identify|enumerate|which|what|how many|any|are\s+there)\b[^.;\n]*\b(?:open|listening|active)\s+(?:port|ports)\b",
        lower,
    )

    _unsupported_mutation = (
        re.search(r"\b(?:reboot|poweroff|halt|suspend|hibernate|shut\s*down)\b", lower)
        or (re.search(r"\b(?:block|open|close|allow|deny|drop)\s+(?:port|ports)\b", lower) and not _read_only_open_ports_query)
        or re.search(r"\b(?:add|delete|remove|drop|allow|deny|block|open|close)\s+(?:a\s+)?(?:firewall|iptables|nftables)\s*(?:rule)?\b", lower)
        or re.search(r"\biptables\s+-\w*[ADICRFJW]\w*\b", lower)
        or re.search(r"\bnft\s+(?:add|delete|insert|replace|create)\b", lower)
        or re.search(r"\bip\s+route\s+(?:add|del|delete|change|replace|append|prepend)\b", lower)
        or re.search(r"\b(?:kill|stop|terminate|pkill|killall|start)\s+(?:the\s+)?(?:process(?:es)?|pid|program)\b", lower)
        or re.search(r"\bkill\s+(?:-\w+\s+)?\d+\b", lower)
        or re.search(r"\bpkill(?:\s+-\w+)*\s+[\w./@:-]+\b", lower)
        or re.search(r"\bkillall(?:\s+-\w+)*\s+[\w./@:-]+\b", lower)
    )
    _shell_syntax = bool(re.search(r"[\x00\n\r]|[|<>]|;|&&|\|\||`|\$\(", lower))
    if _unsupported_mutation:
        kind = "unsupported_system_mutation"
        risk = "high"
        authorization = "operator-controlled system mutation"
        status = "rejected"
        notes.append("Vortex Terminal has no reviewed adapter for this host-mutation intent and will not fabricate an equivalent read-only command.")
        notes.append("No command was created. Approve only the reviewed, typed plans shown by Vortex Terminal for supported operations.")
    elif _shell_syntax:
        kind = "unsupported_shell_syntax"
        risk = "high"
        authorization = "operator-controlled command interpretation"
        status = "rejected"
        notes.append("Vortex Terminal executes reviewed argv only and does not interpret shell pipelines, redirection, command substitution, or compound operators.")
        notes.append("Use a PTY session for a real interactive shell, or ask for a narrower single reviewed command.")
    elif re.search(r"\b(?:show|read|open|view|cat)\s+(?:config\s+)?file\s+(/[^\s;]+)", lower):
        kind = "filesystem_read"
        raw_match = re.search(r"(?:show|read|open|view|cat)\s+(?:config\s+)?file\s+(/[^\s;]+)", lower)
        candidate = safe_file_target(raw_match.group(1)) if raw_match else None
        if candidate is None:
            status = "clarified"; notes.append("Vortex Terminal only reads safe, non-secret files by absolute path; provide a path under /etc, /var/log, /home, /root, /usr, or /opt.")
        elif probe_executable("cat")["state"] != "installed":
            status = "unavailable"; missing.append("cat"); notes.append("TOOL MISSING: cat; the requested file was not read.")
        else:
            specs.append(adapter_command("linux.filesystem.read", "cat", ["cat", str(candidate)], cwd, required="cat", explanation=f"Read the observed regular text file {candidate} only; it is not modified."))
            status = "planned"; notes.append("Bounded read-only file inspection; secret-key and credential files are refused.")
    elif lower.startswith("explain ") or lower.startswith("what does ") or lower.startswith("why does "):
        kind = "explanation"
        command = request.split(" ", 1)[1] if " " in request else ""
        try:
            import shlex
            argv = shlex.split(command)
        except ValueError:
            argv = []
        if not argv or any(x in command for x in (";", "&&", "||", "|", ">", "<")):
            notes.append("This request contains shell syntax or is incomplete; Vortex Terminal will explain concepts without executing it.")
        else:
            notes.append(f"{argv[0]} would be invoked with {len(argv) - 1} argument(s). No command will be executed by ask or plan.")
        status = "clarified"
    elif re.search(r"(?<!-)\b(?:help|capabilities|what can you do)\b", lower) or lower.strip() in {"hello", "hi", "hey"}:
        kind = "help"
        status = "clarified"
        notes.append("Vortex Terminal reads only reviewed local adapters before any typed plan is approved. Common areas include identity, system health, memory/CPU, files and directories, processes, Git, services/journal, listening ports, network interfaces/routes, disk usage, and installed packages.")
        notes.append("Active cybersecurity work (nmap, nuclei, gobuster, curl, ping, DNS/WHOIS, SSH) requires an authorized engagement with an owner, target scope, limits, and expiry.")
    elif re.search(r"\bssh\b", lower) and (any(word in lower for word in ("diagnos", "config", "connection", "connect")) or re.search(r"\bssh\s+(?:to|for|towards)\s+", lower)):
        kind = "ssh_diagnostics"
        active_connection = bool(re.search(r"\b(?:test|check|diagnose)\b.*\bssh\b.*\b(?:connection|connect|connectivity)\b", lower) or re.search(r"\bssh\s+connectivity\b", lower))
        target_match = (
            re.search(r"\bssh\s+(?:config|diagnostics?|connection)\s+(?:for|to)\s+([A-Za-z0-9][A-Za-z0-9_.-]*)", lower)
            or re.search(r"\bssh\s+(?:to|for|towards)\s+([A-Za-z0-9][A-Za-z0-9_.-]*)", lower)
            or re.search(r"\bssh\s+(?:config|diagnostics?|connection)\s+([A-Za-z0-9][A-Za-z0-9_.-]*)", lower)
        )
        target = target_match.group(1) if target_match else None
        if not target:
            status = "clarified"
            notes.append("Provide one SSH host alias or hostname. Vortex Terminal will not read key contents or guess a target.")
        elif probe_executable("ssh")["state"] != "installed":
            status = "unavailable"; missing.append("ssh"); notes.append("TOOL MISSING: ssh; no SSH facts were observed.")
        elif active_connection:
            risk = "high"; authorization = "authorized SSH diagnostic required"
            if offline:
                status = "unavailable"; notes.append("OFFLINE mode blocks outbound SSH diagnostics; no connection was attempted.")
            elif not engagement:
                if closed_engagement:
                    status = "rejected"; notes.append("Engagement is closed or expired; no SSH connection was planned.")
                elif unknown_engagement:
                    status = "rejected"; notes.append("Engagement not found; no SSH connection was planned.")
                else:
                    status = "clarified"; notes += ["An active SSH connection diagnostic requires an engagement with the exact authorized host.", "Create an engagement before connecting; Vortex Terminal never bypasses host verification."]
            elif not target_in_engagement(target, engagement):
                status = "rejected"; notes.append("SSH target is outside the active engagement scope: " + target)
            elif _load("security.scope").excluded(target, engagement):
                status = "rejected"; notes.append("SSH target is on the engagement exclusion list: " + target)
            else:
                network_facts = resolve_targets([target])
                if network_facts["state"] != "observed":
                    status = "unavailable"; notes.append("SSH target DNS could not be resolved; no connection was attempted.")
                else:
                    specs.append(adapter_command("linux.ssh.connection", "ssh", ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=1", "-o", "StrictHostKeyChecking=yes", "-o", "ProxyCommand=none", "-o", "ProxyJump=none", "-o", "PermitLocalCommand=no", "-o", "ClearAllForwardings=yes", "--", target, "true"], cwd, required="ssh", scope=[target], explanation=f"Perform a bounded, non-interactive direct SSH connectivity check to {target}; user/system config, proxies, forwarding, password prompts, local commands, and host-key bypass are disabled."))
                    status = "planned"
                    notes += ["This is an outbound connectivity diagnostic and requires explicit approval.", "BatchMode prevents password capture; StrictHostKeyChecking=yes prevents host-verification bypass."]
        else:
            specs.append(adapter_command("linux.ssh.config", "ssh", ["ssh", "-F", "/dev/null", "-G", "-o", "ProxyCommand=none", "-o", "ProxyJump=none", "-o", "PermitLocalCommand=no", "-o", "ClearAllForwardings=yes", "--", target], cwd, required="ssh", explanation=f"Resolve OpenSSH's safe built-in defaults for {target} without loading user/system configuration or opening a connection."))
            status = "planned"
            notes += ["Safe default SSH diagnostics; -F /dev/null prevents Match exec, ProxyCommand, and other local configuration from launching commands.", "This adapter does not connect to the target or read private keys. A real connection requires a separate explicitly approved plan."]
    elif not parse_package_request(lower)[0] and not parse_service(lower) and any(word in lower for word in ("docker", "podman", "container")) and any(word in lower for word in ("stop", "start", "restart", "remove", "delete", "rm", "prune", "create", "run", "compose")):
        kind = "container_mutation"
        risk = "high"
        authorization = "operator-controlled container mutation"
        status = "clarified"
        notes.append("Container lifecycle changes are not supported by the reviewed container adapter; no container was started, stopped, removed, pruned, or composed.")
        notes.append("Create an explicit operator plan through the packaged tooling; Vortex Terminal will not guess a container mutation.")
    elif not parse_package_request(lower)[0] and not parse_service(lower) and any(word in lower for word in ("docker", "podman", "container")) and any(word in lower for word in ("log", "logs")):
        kind = "container_logs"
        runtime_info = local_container_runtime()
        runtime, runtime_argv = runtime_info if runtime_info else (None, [])
        match = re.search(r"(?:logs?|container)\s+(?:for\s+)?(?:container\s+)?([A-Za-z0-9][A-Za-z0-9_.-]{0,127})", lower)
        container_id = match.group(1) if match else None
        if not runtime:
            status = "unavailable"; missing.extend([name for name in ("docker", "podman") if probe_executable(name)["state"] != "installed"]); notes.append("TOOL MISSING OR UNSAFE ENDPOINT: no safe local Docker socket or local Podman engine was found; remote contexts are never contacted implicitly.")
        elif not container_id or container_id in {"logs", "container"}:
            status = "clarified"; notes.append("Provide one container name or ID; log collection is bounded to 200 lines.")
        else:
            specs.append(adapter_command("linux.containers.logs", runtime, [*runtime_argv, "logs", "--tail", "200", "--timestamps", container_id], cwd, required=runtime, explanation=f"Collect at most 200 timestamped lines from the local {runtime} container {container_id}; configured remote contexts are disabled and no container state changes."))
            status = "planned"; notes += [f"Detected runtime: {runtime}. Logs are read-only and bounded.", "Log content is untrusted evidence; no vulnerability finding is inferred."]
    elif not parse_package_request(lower)[0] and not parse_service(lower) and any(word in lower for word in ("docker", "podman")) and any(word in lower for word in ("diagnos", "not working", "broken", "failing")):
        kind = "container_diagnose"
        runtime_info = local_container_runtime()
        runtime, runtime_argv = runtime_info if runtime_info else (None, [])
        if not runtime:
            status = "unavailable"
            missing.extend([name for name in ("docker", "podman") if probe_executable(name)["state"] != "installed"])
            notes.append("TOOL MISSING OR UNSAFE ENDPOINT: no safe local Docker socket or local Podman engine was found; remote contexts are never contacted implicitly.")
        else:
            specs.append(adapter_command("linux.containers.diagnose", runtime, [*runtime_argv, "--version"], cwd, required=runtime, explanation=f"Confirm the installed {runtime} client version with remote mode disabled."))
            specs.append(adapter_command("linux.containers.diagnose", runtime, [*runtime_argv, "info"], cwd, required=runtime, explanation=f"Inspect the local {runtime} daemon/user context without changing containers."))
            specs.append(adapter_command("linux.containers.diagnose", runtime, [*runtime_argv, "ps", "--all", "--no-trunc"], cwd, required=runtime, explanation=f"List local {runtime} containers after daemon facts are observed."))
            status = "planned"
            notes += [f"Multi-step read-only diagnosis using {runtime}.", "Vortex Terminal stops when daemon facts and container lists are observed; it does not apply a fix unless a separate approved plan is created."]
    elif not parse_package_request(lower)[0] and not parse_service(lower) and any(word in lower for word in ("docker", "podman", "container")):
        kind = "container_inspection"
        runtime_info = local_container_runtime()
        runtime, runtime_argv = runtime_info if runtime_info else (None, [])
        if not runtime:
            status = "unavailable"
            missing.extend([name for name in ("docker", "podman") if probe_executable(name)["state"] != "installed"])
            notes.append("TOOL MISSING OR UNSAFE ENDPOINT: no safe local Docker socket or local Podman engine was found; remote contexts are never contacted implicitly.")
        else:
            specs.append(adapter_command("linux.containers.inspect", runtime, [*runtime_argv, "ps", "--all", "--no-trunc"], cwd, required=runtime, explanation=f"List local {runtime} containers with configured remote contexts disabled and without changing state."))
            status = "planned"
            notes += [f"Detected runtime: {runtime}. The command is read-only and does not start, stop, remove, or prune containers.", "Container daemon output is observed only; no image or vulnerability conclusion is inferred."]
    elif parse_package_request(lower)[0]:
        package_operation, package_name = parse_package_request(lower)
        kind = "package_operation"
        risk = "high"
        authorization = "privileged package operation"
        if package_operation == "install" and package_name:
            rollback = {"available": True, "strategy": "fresh-plan-required", "inverse": ["remove", package_name], "warning": "Removal may not restore dependency state; create and review a fresh plan."}
        elif package_operation == "remove" and package_name:
            rollback = {"available": True, "strategy": "fresh-plan-required", "inverse": ["install", package_name], "warning": "The original version/source may not be restored."}
        else:
            rollback = {"available": False, "strategy": "snapshot-or-distro-recovery", "warning": "Upgrades have no automatic rollback; use a tested snapshot or package downgrade plan."}
        ready, apt_missing = apt_tools_ready()
        locks = apt_lock_state()
        reboot = reboot_required_state()
        if not ready:
            status = "unavailable"
            missing.extend(apt_missing)
            notes.append("Required apt/dpkg executables are unavailable; no package command was created.")
        elif locks["blocked"]:
            status = "unavailable"
            notes.append("An apt/dpkg lock is currently held; no package command was created.")
            notes.append(json.dumps(locks, sort_keys=True))
        elif package_operation in ("install", "remove") and not package_name:
            status = "clarified"
            notes.append(f"Tell Vortex Terminal the exact package to {package_operation}; package names are parsed, not concatenated shell text.")
        else:
            specs.append(adapter_command("linux.packages.apt", "dpkg", ["dpkg", "--audit"], cwd, required="dpkg", explanation="Check for incomplete dpkg state before any package operation.", privilege="user"))
            if package_name:
                specs.append(adapter_command("linux.packages.apt", "apt-cache", ["apt-cache", "policy", package_name], cwd, required="apt-cache", explanation=f"Show the installed/candidate version, architecture, and repository policy for {package_name}.", privilege="user"))
                specs.append(adapter_command("linux.packages.apt", "apt-cache", ["apt-cache", "show", package_name], cwd, required="apt-cache", explanation=f"Show package metadata and declared dependencies for {package_name}.", privilege="user"))
                specs.append(adapter_command("linux.packages.apt", "dpkg-query", ["dpkg-query", "-W", "-f=${Status} ${Version} ${Architecture}\n", package_name], cwd, required="dpkg-query", explanation=f"Report the locally installed state of {package_name}; exit 1 means the exact package is absent and is an expected observation.", privilege="user"))
                specs[-1]["success_exit_codes"] = [0, 1]
                specs[-1]["package_observation"] = "before"
            if probe_executable("apt-mark")["state"] == "installed":
                specs.append(adapter_command("linux.packages.apt", "apt-mark", ["apt-mark", "showhold"], cwd, required="apt-mark", explanation="Report held packages that may affect the requested operation.", privilege="user"))
            if package_operation == "install":
                preflight = ["apt-get", "-s", "--no-remove", "install", package_name]
                mutation = ["apt-get", "--assume-yes", "--no-remove", "install", package_name]
            elif package_operation == "remove":
                preflight = ["apt-get", "-s", "remove", package_name]
                mutation = ["apt-get", "--assume-yes", "remove", package_name]
            else:
                preflight = ["apt-get", "-s", "--no-remove", "upgrade"]
                mutation = ["apt-get", "--assume-yes", "--no-remove", "upgrade"]
            specs.append(adapter_command("linux.packages.apt", "apt-get", preflight, cwd, required="apt-get", explanation="Run a fresh apt preflight immediately before mutation; dependency changes and removals are observed, not assumed.", privilege="user", timeout=900))
            specs.append(adapter_command("linux.packages.apt", "apt-get", mutation, cwd, required="apt-get", explanation="Apply only the exact package operation after the preceding preflight and explicit approval. No repository trust bypass or auto-update is included.", privilege="root-required", timeout=900))
            if package_name:
                verification = adapter_command("linux.packages.apt", "dpkg-query", ["dpkg-query", "-W", "-f=${Status} ${Version} ${Architecture}\n", package_name], cwd, required="dpkg-query", explanation=f"Verify the exact post-operation package state for {package_name}; Vortex Terminal reports success only when this observation matches the requested action.", privilege="user")
                verification["success_exit_codes"] = [0] if package_operation == "install" else [1]
                verification["package_observation"] = "after"
                verification["expected_package_state"] = "installed" if package_operation == "install" else "absent"
                specs.append(verification)
            else:
                verification = adapter_command("linux.packages.apt", "dpkg", ["dpkg", "--audit"], cwd, required="dpkg", explanation="Verify that dpkg reports no incomplete package state after the upgrade.", privilege="user")
                verification["package_observation"] = "after"
                verification["expected_dpkg_state"] = "consistent"
                specs.append(verification)
            status = "planned"
            notes += ["Package source, candidate/installed version, dependency impact, held state, and preflight output must be reviewed before execution.", json.dumps(locks, sort_keys=True) if locks["unknown"] else "apt/dpkg locks were available during planning and are rechecked by apt at execution.", f"Reboot required marker: {reboot['required']}" + (f" ({', '.join(reboot['packages'])})" if reboot['packages'] else ""), "The final apt command requires root; Vortex Terminal never invokes sudo or captures a password.", "No apt update, PPA, third-party repository, unauthenticated package, curl-piped installer, or arbitrary .deb is allowed."]
    elif not parse_package_request(lower)[0] and any(phrase in lower for phrase in ("installed packages", "packages installed", "package inventory", "list all packages", "what packages are installed", "list installed packages", "dpkg-query")):
        kind = "plan"
        if probe_executable("dpkg-query")["state"] != "installed":
            status = "unavailable"; missing.append("dpkg-query"); notes.append("TOOL MISSING: dpkg-query; no installed package inventory was observed.")
        else:
            specs.append(adapter_command("linux.system.packages", "dpkg-query", ["dpkg-query", "-W", "-f=${binary:Package}\t${Version}\n"], cwd, required="dpkg-query", explanation="List observed installed Debian package names and versions without changing package state."))
            status = "planned"; notes.append("Read-only installed package inventory; no package is removed, installed, or upgraded.")
    elif any(phrase in lower for phrase in ("show mount", "show mounts", "mounted filesystems", "list mounts", "findmnt", "mount table")) or lower.strip() in {"mount", "findmnt", "findmnt -t"}:
        kind = "plan"
        if probe_executable("findmnt")["state"] != "installed":
            status = "unavailable"
            missing.append("findmnt")
            notes.append("TOOL MISSING: findmnt; no mount table was observed.")
        else:
            specs.append(adapter_command("linux.filesystem.usage", "findmnt", ["findmnt", "--output", "TARGET,SOURCE,FSTYPE,SIZE,USED,AVAIL,USE%,OPTIONS", "--notruncate"], cwd, required="findmnt", explanation="Show the observed mount table without changing mounts."))
            status = "planned"
            notes.append("Read-only mount table inspection; no filesystem is mounted or unmounted.")
    elif any(phrase in lower for phrase in ("block devices", "block device", "show partitions", "list partitions", "disk devices", "lsblk", "partition table", "disk layout", "show disks", "show disk")) or "fdisk" in lower or "parted" in lower:
        kind = "plan"
        if "fdisk" in lower or lower.strip() in {"fdisk -l", "fdisk -l full"}:
            executable, argv, adapter_id = "fdisk", ["fdisk", "-l"], "linux.system.storage"
        elif "parted" in lower or lower.strip() in {"parted -l"}:
            executable, argv, adapter_id = "parted", ["parted", "-l"], "linux.system.storage"
        else:
            executable, argv, adapter_id = "lsblk", ["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT"], "linux.system.storage"
        if probe_executable(executable)["state"] != "installed":
            # A partition layout ask is still answerable from the observed block
            # device table when lsblk exists. Only a literal fdisk/parted request
            # stays unavailable rather than silently switching tools.
            if executable != "lsblk" and probe_executable("lsblk")["state"] == "installed":
                specs.append(adapter_command("linux.system.storage", "lsblk", ["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT"], cwd, required="lsblk", explanation="The requested partition tool is absent; lsblk lists observed block devices and mounts without changing storage."))
                status = "planned"; missing.append(executable); notes.append(f"TOOL MISSING: {executable}; lsblk was used to read the observed block layout instead.")
            else:
                status = "unavailable"; missing.append(executable); notes.append(f"TOOL MISSING: {executable}; no block storage facts were observed.")
        else:
            specs.append(adapter_command(adapter_id, executable, argv, cwd, required=executable, explanation="List observed block devices, partitions, and mounts without changing storage."))
            status = "planned"; notes.append("Read-only block storage inspection; no filesystem is mounted or modified.")
    elif any(phrase in lower for phrase in ("usb devices", "usb", "show usb", "list usb")):
        kind = "plan"
        if probe_executable("lsusb")["state"] != "installed":
            status = "unavailable"; missing.append("lsusb"); notes.append("TOOL MISSING: lsusb; no USB device facts were observed.")
        else:
            specs.append(adapter_command("linux.system.hardware", "lsusb", ["lsusb"], cwd, required="lsusb", explanation="List observed USB devices without changing device state."))
            status = "planned"; notes.append("Read-only hardware inspection.")
    elif any(phrase in lower for phrase in ("route table", "routing table", "show routes", "show route", "ip route", "list routes", "default gateway")) or lower.strip() in {"route"}:
        kind = "plan"
        if probe_executable("ip")["state"] != "installed":
            status = "unavailable"; missing.append("ip"); notes.append("TOOL MISSING: ip; no routing table was observed.")
        else:
            specs.append(adapter_command("linux.network.routes", "ip", ["ip", "route", "show"], cwd, required="ip", explanation="Show the observed kernel routing table without changing routes."))
            status = "planned"; notes.append("Read-only routing table inspection; no route is added, deleted, or changed.")
    elif any(phrase in lower for phrase in ("firewall rules", "show firewall", "list firewall", "iptables", "nftables", "nft list", "nft ruleset")) or any(word in lower for word in ("firewall", "nft")):
        kind = "plan"
        if probe_executable("nft")["state"] == "installed":
            executable, argv, adapter_id = "nft", ["nft", "list", "ruleset"], "linux.network.firewall"
        elif probe_executable("iptables")["state"] == "installed":
            executable, argv, adapter_id = "iptables", ["iptables", "-S"], "linux.network.firewall"
        else:
            executable, argv, adapter_id = None, [], None
        if not executable:
            status = "unavailable"; missing.extend([tool for tool in ("nft", "iptables") if probe_executable(tool)["state"] != "installed"]); notes.append("TOOL MISSING: nft/iptables were not found; no firewall rules were observed.")
        else:
            specs.append(adapter_command(adapter_id, executable, argv, cwd, required=executable, explanation="Show observed firewall rules without modifying any rule or chain."))
            status = "planned"; notes.append("Read-only firewall ruleset inspection; no rule, chain, or policy is changed.")
    elif any(phrase in lower for phrase in ("wifi networks", "wireless networks", "show wifi", "list wifi", "internet")) or any(word in lower for word in ("nmcli", "iw")):
        kind = "plan"
        if probe_executable("nmcli")["state"] == "installed":
            executable, argv, adapter_id = "nmcli", ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list"], "linux.network.wifi"
        elif probe_executable("iw")["state"] == "installed":
            executable, argv, adapter_id = "iw", ["iw", "dev", "wifi", "list"], "linux.network.wifi"
        else:
            executable, argv, adapter_id = None, [], None
        if not executable:
            status = "unavailable"; missing.extend([tool for tool in ("nmcli", "iw") if probe_executable(tool)["state"] != "installed"]); notes.append("TOOL MISSING: nmcli/iw were not found; no wireless facts were observed.")
        else:
            specs.append(adapter_command(adapter_id, executable, argv, cwd, required=executable, explanation="Show observed wireless interface/network facts without changing the radio or profiles."))
            status = "planned"; notes.append("Read-only wireless inspection; no network is joined, disconnected, or changed.")
    elif parse_systemd_mutation(lower):
        action, unit, user_mode = parse_systemd_mutation(lower) or ("", "", False)
        kind = "systemd_mutation"
        risk = "high"
        authorization = "user-scoped service operation" if user_mode else "privileged service operation"
        inverse = {"start": "stop", "stop": "start", "enable": "disable", "disable": "enable"}.get(action)
        rollback = {"available": bool(inverse), "strategy": "fresh-plan-required", "inverse": [inverse, unit] if inverse else [], "warning": "Restart has no automatic inverse; inspect service state and create a fresh plan." if not inverse else "Inverse action still requires a fresh plan and confirmation."}
        context = detect_context()
        user_bus_available = context.get("systemd_context", {}).get("user_bus", {}).get("state") == "available"
        systemd_available = user_bus_available if user_mode else context["systemd"]
        if not systemd_available or probe_executable("systemctl")["state"] != "installed":
            status = "unavailable"
            missing.append("systemd-user-bus" if user_mode else "systemd")
            notes.append("The requested systemd context is not usable; no service mutation was created.")
        else:
            prefix = ["systemctl", "--user"] if user_mode else ["systemctl"]
            privilege = "user" if user_mode else "root-required"
            specs.append(adapter_command("linux.systemd.mutate", "systemctl", [*prefix, "show", unit, "--property=Id,Description,LoadState,ActiveState,SubState,UnitFileState", "--no-pager"], cwd, required="systemctl", explanation=f"Freshly verify the {('user ' if user_mode else '')}description, active state, and persistence state of {unit} before mutation.", privilege="user"))
            specs.append(adapter_command("linux.systemd.mutate", "systemctl", [*prefix, "--no-pager", "--no-ask-password", action, unit], cwd, required="systemctl", explanation=f"Perform the explicitly approved {('user ' if user_mode else '')}{action} operation on {unit}; no sudo escalation is inferred.", privilege=privilege))
            status = "planned"
            notes += [f"Fresh systemd {('user-bus ' if user_mode else '')}state for {unit} is required immediately before {action}.", "This is a service mutation and may interrupt workloads; Vortex Terminal will not run it without explicit approval.", "enable/disable are persistent changes. daemon-reload, mask, vacuum, and default-target changes are not supported."]
    elif any(word in lower for word in ("sqlmap", "msfconsole", "metasploit")):
        kind = "authorized_engagement"
        risk = "high"
        authorization = "active engagement required"
        status = "unavailable"
        notes.append("ADAPTER NOT IMPLEMENTED: sqlmap/msfconsole remain catalog probes only. No command was created and no output was fabricated.")
    elif any(word in lower for word in ("nmap", "nuclei", "ffuf", "nikto", "amass", "gobuster", "curl", "ping", "nslookup", "whois", "reachable", "reachability", "connectivity", "http headers", "web application", "enumerate the web", "directory brute", "directory bust", "brute force director", "content discovery", "resolve", "traceroute", "trace route")) or re.search(r"\bdig\b", lower) or re.search(r"\bscan\b", lower) or re.search(r"\b(?:is|are)\s+(?:[a-z0-9-]+\.)+[a-z]{2,}\s+(?:up|online|reachable|running|active|responding)\b", lower) or lower.strip() in {"host"}:
        kind = "authorized_engagement"
        risk = "high"
        authorization = "active engagement required"
        tool = next((name for name in ("nslookup", "dig", "whois", "nmap", "nuclei", "ffuf", "nikto", "amass", "gobuster", "curl", "ping", "traceroute") if name in lower), None)
        if not tool:
            if "resolve" in lower:
                tool = "nslookup"
            elif "trace route" in lower or "traceroute" in lower:
                tool = "traceroute"
            elif any(word in lower for word in ("reachable", "reachability", "connectivity", "ping")) or re.search(r"\b(?:is|are)\s+\S+\s+(?:up|online|reachable|running|active|responding)\b", lower):
                tool = "ping"
            elif any(word in lower for word in ("directory brute", "directory bust", "brute force director", "content discovery")):
                tool = "gobuster"
            else:
                tool = "nmap"
        targets = re.findall(r"https?://[^\s,]+|\b(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}\b|\b(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?\b", request)
        if offline:
            status = "unavailable"
            notes += ["OFFLINE mode blocks outbound network operations; no assessment command was planned."]
        elif not engagement:
            if closed_engagement:
                status = "rejected"
                notes.append("Engagement is closed or expired; no assessment command was created.")
            elif unknown_engagement:
                status = "rejected"
                notes.append("Engagement not found; no assessment command was created.")
            else:
                status = "clarified"
                notes += ["Active cybersecurity work requires an engagement before a target or network tool can run.", "Create an engagement with an owner/authorization reference, canonical targets, limits, and an expiry."]
        elif not targets:
            status = "clarified"
            notes.append("Tell Vortex Terminal the exact authorized hostname, URL, IP, or CIDR target.")
        else:
            try:
                normalized = [normalize_target(t.rstrip(".,")) for t in targets]
            except PolicyError as exc:
                raise PolicyError(str(exc)) from exc
            out_scope = [target for target in normalized if not target_in_engagement(target, engagement)]
            try:
                scope_mod = _load("security.scope")
            except Exception:
                scope_mod = None
            excluded_hits = [] if out_scope else (list(normalized) if scope_mod is None else [target for target in normalized if scope_mod.excluded(target, engagement)])
            if out_scope:
                status = "rejected"
                notes.append("Target is outside the active engagement scope: " + ", ".join(out_scope))
            elif excluded_hits:
                status = "rejected"
                notes.append("Target is on the engagement exclusion list: " + ", ".join(excluded_hits))
            elif probe_executable(tool)["state"] != "installed":
                status = "unavailable"
                missing.append(tool)
                notes.append(f"TOOL MISSING: {tool}. The host probe found no executable; no scan output exists.")
            else:
                network_facts = resolve_targets(normalized)
                adapter_id = None
                explanation = ""
                args = []
                if network_facts["state"] != "observed":
                    status = "unavailable"
                    notes.append("Target DNS resolution was not observed; no network command was created.")
                elif tool == "nmap":
                    for target in normalized:
                        if "/" in target:
                            try:
                                if ipaddress.ip_network(target, strict=False).num_addresses > ADAPTER_MANIFESTS["security.nmap.discovery"]["limits"]["max_cidr_hosts"]:
                                    raise PolicyError("nmap CIDR is larger than the 256-host adapter limit")
                            except ValueError as exc:
                                raise PolicyError("nmap target must be a valid host or bounded CIDR") from exc
                    ports_match = re.search(r"(?:ports?|tcp)\s+([0-9][0-9, -]*)", lower)
                    port_args: list[str] = []
                    if ports_match:
                        raw_ports = [piece for piece in re.split(r"[,\s-]+", ports_match.group(1)) if piece]
                        ports = sorted({int(piece) for piece in raw_ports})
                        if any(port < 1 or port > 65535 for port in ports) or len(ports) > 32:
                            raise PolicyError("nmap port list must contain at most 32 valid ports")
                        port_args = ["-p", ",".join(str(port) for port in ports)]
                    args = ["nmap", "-sV", "--version-light", "--max-retries", "2", "-T2", "--host-timeout", "120s", *port_args, "-oX", str(store.root / ("evidence-" + secrets.token_hex(8) + ".xml")), normalized[0]]
                    adapter_id = "security.nmap.discovery"
                    explanation = "Run the installed nmap adapter with conservative timing, bounded targets/ports, and XML evidence output."
                elif tool == "curl":
                    if not all(target.lower().startswith(("http://", "https://")) for target in normalized):
                        raise PolicyError("curl adapter requires an explicit HTTP(S) URL")
                    args = ["curl", "--disable", "--fail", "--silent", "--show-error", "--max-redirs", "0", "--max-time", "15", "--proto", "=http,https", "--dump-header", "-", "--output", "/dev/null", normalized[0]]
                    adapter_id = "security.http.headers"
                    explanation = "Inspect real HTTP response headers without following redirects; any Location target requires a fresh scope check."
                elif tool == "ping":
                    if any("/" in target for target in normalized):
                        raise PolicyError("ping accepts one hostname or IP inside scope; a CIDR is not supported")
                    if len(normalized) > 1:
                        raise PolicyError("ping adapter accepts exactly one scoped host; use a fresh plan for additional targets")
                    args = ["ping", "-c", "2", "-W", "2", normalized[0]]
                    adapter_id = "linux.network.ping"
                    explanation = "Send two bounded ICMP echo requests to the exact scoped host; no sweep or continuous stream is used."
                elif tool in {"nslookup", "dig"}:
                    if len(normalized) > 1:
                        raise PolicyError("DNS lookup accepts one scoped hostname at a time")
                    lookup = normalized[0]
                    if "/" in lookup or lookup.startswith(("http://", "https://")):
                        raise PolicyError("DNS lookup requires a bare hostname or IP inside scope")
                    if tool == "nslookup":
                        args = ["nslookup", "-timeout=5", "-retry=1", lookup]
                    else:
                        args = ["dig", "-r", "+short", "+time=5", "+tries=1", lookup]
                    adapter_id = "linux.network.dns"
                    explanation = "Perform one bounded DNS query for the exact scoped host; no zone transfer, brute force, or recursive enumeration is attempted."
                elif tool == "whois":
                    if len(normalized) > 1:
                        raise PolicyError("whois accepts one scoped domain or IP at a time")
                    registry = normalized[0]
                    if "/" in registry or registry.startswith(("http://", "https://")):
                        raise PolicyError("whois requires a bare domain or IP inside scope")
                    args = ["whois", "-H", registry]
                    adapter_id = "linux.network.whois"
                    explanation = "Perform one bounded registry lookup for the exact scoped domain or IP; no WHOIS server brute force is attempted."
                else:
                    try:
                        scanners = _load("security.scanners")
                    except Exception:
                        scanners = None
                    proposal = scanners.build_scan(tool, normalized, request) if scanners else {"ok": False, "reason": f"ADAPTER NOT IMPLEMENTED: {tool}; no command was created."}
                    if proposal.get("ok"):
                        proposed_args = list(proposal.get("argv") or [])
                        proposed_adapter = proposal.get("adapter_id")
                        if not proposed_adapter or not proposed_args:
                            status = "unavailable"
                            notes.append(f"Scanner returned an incomplete proposal for {tool}; no command was created.")
                            adapter_id = None
                        else:
                            args = proposed_args
                            adapter_id = proposed_adapter
                            explanation = proposal.get("explanation") or ""
                    else:
                        status = "unavailable"
                        if proposal.get("missing"):
                            missing.append(str(proposal["missing"]))
                        notes.append(str(proposal.get("reason") or f"ADAPTER NOT IMPLEMENTED: {tool}; no command was created."))
                        adapter_id = None
                if adapter_id:
                    specs.append(adapter_command(adapter_id, tool, args, cwd, required=tool, scope=normalized, explanation=explanation))
                    status = "planned"
                notes += ["This is active authorized assessment, not a generic shell command.", "Targets, DNS, redirects, limits, and engagement expiry must be checked again at execution."]
    elif any(phrase in lower for phrase in ("ip address", "network interface", "show interfaces", "list interfaces", "network config", "check my network", "what is my ip", "my ip address", "show ip")) or lower.strip() in {"ip addr", "ip address"}:
        kind = "network_interfaces"
        if probe_executable("ip")["state"] != "installed":
            status = "unavailable"; missing.append("ip"); notes.append("TOOL MISSING: ip; no interface facts were observed.")
        else:
            specs.append(adapter_command("linux.network.interfaces", "ip", ["ip", "-br", "addr"], cwd, required="ip", explanation="List observed network interfaces and addresses without changing configuration."))
            status = "planned"; notes.append("Read-only interface inspection. No routes, firewall, or DNS are modified.")
    elif lower.strip() in {"date", "time"} or "what time" in lower or "current date" in lower:
        kind = "clock"
        if probe_executable("date")["state"] != "installed":
            status = "unavailable"; missing.append("date"); notes.append("TOOL MISSING: date; no clock fact was observed.")
        else:
            specs.append(adapter_command("linux.system.clock", "date", ["date", "--iso-8601=seconds"], cwd, required="date", explanation="Report the host clock as observed."))
            status = "planned"; notes.append("Read-only clock observation.")
    elif any(phrase in lower for phrase in ("kernel modules", "loaded modules", "lsmod", "dmesg", "show dmesg", "kernel ring buffer", "pci devices", "show pci")) or lower.strip() in {"lsmod", "dmesg", "lspci"}:
        kind = "plan"
        if "pci" in lower or lower.strip() == "lspci":
            executable = "lspci"
            if probe_executable(executable)["state"] != "installed":
                status = "unavailable"; missing.append("lspci"); notes.append("TOOL MISSING: lspci; no PCI device facts were observed.")
            else:
                specs.append(adapter_command("linux.system.hardware", "lspci", ["lspci", "-mm"], cwd, required="lspci", explanation="List observed PCI devices without changing device state."))
                status = "planned"; notes.append("Read-only PCI inspection.")
        elif "dmesg" in lower or "ring buffer" in lower:
            executable = "dmesg"
            if probe_executable(executable)["state"] != "installed":
                status = "unavailable"; missing.append("dmesg"); notes.append("TOOL MISSING: dmesg; no kernel ring buffer was observed.")
            else:
                specs.append(adapter_command("linux.system.health", "dmesg", ["dmesg", "--nopager", "--level=err,warn"], cwd, required="dmesg", explanation="Read the observed kernel ring buffer warning and error lines without changing kernel state."))
                status = "planned"; notes.append("Read-only bounded dmesg inspection.")
        else:
            if Path("/proc/modules").is_file() and probe_executable("cat")["state"] == "installed":
                specs.append(adapter_command("linux.filesystem.read", "cat", ["cat", "/proc/modules"], cwd, required="cat", explanation="Read the observed kernel module list from /proc/modules without loading or unloading any module."))
                status = "planned"; notes.append("Read-only kernel module list.")
            else:
                status = "unavailable"; missing.append("cat"); notes.append("TOOL MISSING: /proc/modules was not readable; no kernel module list was observed.")
        if not specs and status != "unavailable":
            status = "clarified"
    elif any(word in lower for word in ("os-release", "os release", "distro", "distribution", "kernel")) or any(phrase in lower for phrase in ("show os", "what os", "which os", "linux version")) or lower.strip() in {"os", "uname", "uname -a"}:
        kind = "os_release"
        if probe_executable("cat")["state"] != "installed" or not Path("/etc/os-release").is_file():
            status = "unavailable"; missing.append("cat"); notes.append("TOOL MISSING: cannot observe /etc/os-release.")
        else:
            if lower.strip() == "uname -a" or "kernel" in lower or lower.strip() in {"uname"}:
                specs.append(adapter_command("linux.system.health", "uname", ["uname", "-a"], cwd, required="uname", explanation="Identify the running kernel and architecture."))
                status = "planned"; notes.append("Read-only kernel and architecture identification.")
            else:
                specs.append(adapter_command("linux.system.os-release", "cat", ["cat", "/etc/os-release"], cwd, required="cat", explanation="Read the observed /etc/os-release file only."))
                status = "planned"; notes.append("Read-only distribution identification. No packages are changed.")
    elif "lscpu" in lower or "cpu details" in lower or "processor details" in lower:
        kind = "cpu"
        if probe_executable("lscpu")["state"] != "installed":
            status = "unavailable"; missing.append("lscpu"); notes.append("TOOL MISSING: lscpu; no processor table was observed.")
        else:
            specs.append(adapter_command("linux.system.cpu", "lscpu", ["lscpu"], cwd, required="lscpu", explanation="Report observed CPU topology from the host."))
            status = "planned"; notes.append("Read-only processor inspection.")
    elif any(word in lower for word in ("port", "listen", "socket")) or lower.strip().startswith("ss -") or lower.strip() in {"ss", "ss -lntup", "ss -lntpn", "ss -lntn", "ss -tulpn"}:
        if probe_executable("ss")["state"] != "installed":
            status = "unavailable"; missing.append("ss"); notes.append("TOOL MISSING: ss. Install instructions may be shown separately; no socket facts were observed.")
        else:
            specs.append(adapter_command("linux.network.sockets", "ss", ["ss", "-lntup"], cwd, required="ss", explanation="List listening TCP and UDP sockets; process details may require elevated permissions."))
            status = "planned"; notes += ["Read-only local socket inspection.", "The command reports observed sockets only; it does not establish that a service is secure."]
    elif parse_service(lower):
        unit = parse_service(lower)
        assert unit is not None
        user_mode = bool(re.search(r"(?:--user\b|\buser\s+(?:service|unit)\b)", lower))
        context = detect_context()
        user_bus_available = context.get("systemd_context", {}).get("user_bus", {}).get("state") == "available"
        systemd_available = user_bus_available if user_mode else context["systemd"]
        if (not systemd_available or any(probe_executable(tool)["state"] != "installed" for tool in ("systemctl", "journalctl"))):
            status = "unavailable"; missing.extend([tool for tool in ("systemctl", "journalctl") if probe_executable(tool)["state"] != "installed"]); notes.append("The requested systemd context is not usable; no service command was run.")
        else:
            prefix = ["systemctl", "--user"] if user_mode else ["systemctl"]
            journal_prefix = ["journalctl", "--user"] if user_mode else ["journalctl"]
            specs.extend([
                adapter_command("linux.systemd.inspect", "systemctl", [*prefix, "show", unit, "--property=Id,Description,LoadState,ActiveState,SubState,UnitFileState", "--no-pager"], cwd, required="systemctl", explanation=f"Read the factual {('user ' if user_mode else '')}state and persistence of {unit}."),
                adapter_command("linux.systemd.inspect", "journalctl", [*journal_prefix, "-u", unit, "-n", "80", "--no-pager", "--output=short-iso"], cwd, required="journalctl", explanation=f"Read the last bounded {('user ' if user_mode else '')}journal lines for {unit}; no service mutation is requested."),
            ])
            status = "planned"; notes.append("Read-only systemd and journal inspection. Restart/enable/disable require a separate fresh plan and confirmation.")
    elif any(word in lower for word in ("whoami", "who am i", "who am", "current user", "hostname", "username", "user name", "pwd", "working directory", "current directory", "present working directory", "uid", "gid", "groups", "group id", "user id")) or any(phrase in lower for phrase in ("what user am i", "which user am i", "what user are you running as", "what host is this", "which host is this", "what machine is this", "which machine is this", "host name of this machine", "host is this")) or lower.strip() in {"pwd", "id", "hostname"}:
        kind = "identity"
        catalog = [
            ("whoami", ["whoami"], "Report the current user name."),
            ("id", ["id"], "Report user and group identifiers."),
            ("hostname", ["hostname"], "Report the local hostname."),
            ("pwd", ["pwd"], "Report the working directory."),
        ]
        if lower.strip() in {"whoami", "pwd", "hostname"}:
            wanted = {lower.strip()}
        elif lower.strip() == "id" or re.search(r"\b(?:uid|gid|groups|user id|group id)\b", lower):
            wanted = {"id"}
        elif "hostname" in lower or "host name" in lower or "host-name" in lower or "computer name" in lower or any(phrase in lower for phrase in ("what host is this", "which host is this", "what machine is this", "which machine is this", "host name of this machine", "host is this")):
            wanted = {"hostname"}
        elif "pwd" in lower or "working directory" in lower or "current directory" in lower or "present working directory" in lower:
            wanted = {"pwd"}
        elif any(phrase in lower for phrase in ("who am i", "whoami", "current user", "user name", "username", "my user", "what user am i", "which user am i", "what user are you running as")):
            wanted = {"whoami"}
        else:
            wanted = set()
        for executable, argv, explanation in catalog:
            if executable not in wanted:
                continue
            if probe_executable(executable)["state"] == "installed":
                specs.append(adapter_command("linux.system.identity", executable, argv, cwd, required=executable, explanation=explanation))
            else:
                missing.append(executable)
        status = "planned" if specs else "unavailable"
        notes.append("Read-only identity facts from the local host.")
    elif any(phrase in lower for phrase in ("who is logged in", "logged in users", "show logged in", "list logged in", "login history", "who has logged in")) or lower.strip() in {"who", "w", "last", "last -n 20"}:
        kind = "plan"
        if lower.strip() in {"last", "last -n 20"} or "login history" in lower or "who has logged" in lower:
            executable, argv, text = "last", ["last", "-n", "20"], "Report the observed bounded login history."
        else:
            executable, argv, text = "who", ["who"], "Report currently logged-in sessions from the host."
        if probe_executable(executable)["state"] != "installed":
            status = "unavailable"; missing.append(executable); notes.append(f"TOOL MISSING: {executable}; no login session facts were observed.")
        else:
            specs.append(adapter_command("linux.system.login", executable, argv, cwd, required=executable, explanation=text))
            status = "planned"; notes.append("Read-only login session inspection; no session is terminated or altered.")
    elif lower.strip().startswith(("show file ", "read file ", "cat ", "view file ")) or (any(phrase in lower for phrase in ("show file ", "read file ", "open file ", "cat ")) and "/" in lower):
        kind = "filesystem_read"
        raw_match = re.search(r"(?:show|read|open|view|cat)\s+(?:file\s+)?(/[^\s;]+)", lower)
        if not raw_match:
            status = "clarified"; notes.append("Tell Vortex Terminal the absolute path of the text file to read.")
        else:
            candidate = safe_file_target(raw_match.group(1))
            directory = safe_directory_target(raw_match.group(1)) if candidate is None else None
            if candidate is None and directory is None:
                status = "clarified"; notes.append("Vortex Terminal only reads safe, non-secret files by absolute path; provide a path under /etc, /var/log, /home, /root, /usr, or /opt.")
            elif candidate is not None and probe_executable("cat")["state"] != "installed":
                status = "unavailable"; missing.append("cat"); notes.append("TOOL MISSING: cat; the requested file was not read.")
            elif candidate is not None:
                specs.append(adapter_command("linux.filesystem.read", "cat", ["cat", str(candidate)], cwd, required="cat", explanation=f"Read the observed regular text file {candidate} only; it is not modified."))
                status = "planned"; notes.append("Bounded read-only file inspection; secret-key and credential files are refused.")
            elif probe_executable("ls")["state"] != "installed":
                status = "unavailable"; missing.append("ls"); notes.append("TOOL MISSING: ls; no directory listing was observed.")
            else:
                kind = "filesystem_list"
                specs.append(adapter_command("linux.filesystem.list", "ls", ["ls", "-la", str(directory)], cwd, required="ls", explanation=f"List files in {directory} only."))
                status = "planned"; notes.append("Read-only directory listing; no files are modified.")
    elif re.search(r"\b(?:show|read|open|display|view)\s+(/[^\s;]+)", lower):
        match = re.search(r"\b(?:show|read|open|display|view)\s+(/[^\s;]+)", lower)
        target = match.group(1) if match else ""
        candidate = safe_file_target(target) if target else None
        directory = safe_directory_target(target) if target and candidate is None else None
        if candidate is not None:
            kind = "filesystem_read"
            if probe_executable("cat")["state"] != "installed":
                status = "unavailable"; missing.append("cat"); notes.append("TOOL MISSING: cat; the requested file was not read.")
            else:
                specs.append(adapter_command("linux.filesystem.read", "cat", ["cat", str(candidate)], cwd, required="cat", explanation=f"Read the observed regular text file {candidate} only; it is not modified."))
                status = "planned"; notes.append("Bounded read-only file inspection; secret-key and credential files are refused.")
        elif directory is not None:
            kind = "filesystem_list"
            if probe_executable("ls")["state"] != "installed":
                status = "unavailable"; missing.append("ls"); notes.append("TOOL MISSING: ls; no directory listing was observed.")
            else:
                specs.append(adapter_command("linux.filesystem.list", "ls", ["ls", "-la", str(directory)], cwd, required="ls", explanation=f"List files in {directory} only."))
                status = "planned"; notes.append("Read-only directory listing; no files are modified.")
        else:
            kind = "path"
            status = "clarified"; notes.append("Provide an existing absolute file or directory path under a reviewed read root.")
    elif lower.strip() in {"ls", "list files", "list directory", "list all files", "show all files"} or any(phrase in lower for phrase in ("list files", "list the directory", "show files in", "show all files", "list all files", "home directory", "my home directory", "list home")) or re.search(r"\b(?:show|list)\s+(?:all\s+)?files\s+in\s+[^\s]+", lower) or re.search(r"^\s*list\s+(?:the\s+)?(?:contents\s+of\s+)?(/[^\s]*)", lower):
        kind = "filesystem_list"
        target = cwd
        if "home directory" in lower or re.search(r"\bmy\s+home\b", lower) or re.search(r"\blist\s+home\b", lower):
            home = Path(os.path.expanduser("~")).resolve(strict=False)
            if home.is_dir():
                target = home
        elif re.search(r"\b(?:show|list)\s+(?:all\s+)?files\s+in\s+([^\s]+)", lower):
            match = re.search(r"\b(?:show|list)\s+(?:all\s+)?files\s+in\s+([^\s]+)", lower)
            target = safe_directory_target(match.group(1)) if match else None
            if target is None:
                status = "clarified"; notes.append("Provide an existing, non-sensitive directory path.")
        elif re.search(r"\b(?:show|list)\s+(?:the\s+)?directory\s+(/|~)", lower):
            match = re.search(r"\b(?:show|list)\s+(?:the\s+)?directory\s+([^\s]+)", lower)
            if match:
                target = safe_directory_target(match.group(1))
            if target is None:
                status = "clarified"; notes.append("Provide an existing, non-sensitive directory path.")
        elif re.search(r"^\s*list\s+(?:the\s+)?(?:contents\s+of\s+)?(/[^\s]*)", lower):
            match = re.search(r"^\s*list\s+(?:the\s+)?(?:contents\s+of\s+)?(/[^\s]*)", lower)
            target = safe_directory_target(match.group(1)) if match else None
            if target is None:
                status = "clarified"; notes.append("Provide an existing directory path.")
        if target is not None and probe_executable("ls")["state"] != "installed":
            status = "unavailable"; missing.append("ls"); notes.append("TOOL MISSING: ls; no directory listing was observed.")
        elif target is not None:
            specs.append(adapter_command("linux.filesystem.list", "ls", ["ls", "-la", str(target)], cwd, required="ls", explanation=f"List files in {target} only."))
            status = "planned"; notes.append("Read-only directory listing; no files are modified.")
    elif any(word in lower for word in ("process list", "running processes", "list processes", "top processes", "show processes", "process tree", "child process", "processes by", "cpu processes", "memory processes", "my processes", "zombie processes", "thread count", "number of processes", "how many processes", "show pids", "list pids", "all pids", "process 1", "usage for process", "process usage", "process memory", "process cpu")) or lower.strip() in {"ps", "ps -ef", "ps aux", "pstree"}:
        kind = "processes"
        if probe_executable("ps")["state"] != "installed":
            status = "unavailable"; missing.append("ps"); notes.append("TOOL MISSING: ps; no process table was observed.")
        else:
            pid_match = re.search(r"\bprocess(?:es)?\s+(?:number\s+)?(\d{1,8})\b", lower)
            if "tree" in lower or "forest" in lower:
                argv = ["ps", "-ef", "--forest"]
                explanation = "List observed process ancestry without sending signals."
            elif pid_match:
                argv = ["ps", "-p", pid_match.group(1), "-o", "pid,user,pcpu,pmem,comm"]
                explanation = f"Report the observed process with PID {pid_match.group(1)}; no signal is sent."
            elif "my processes" in lower or re.search(r"\bmy\s+process", lower):
                argv = ["ps", "-eo", "pid,user,pcpu,pmem,comm", "--no-headers"]
                explanation = "List observed processes with their owning user so the current user's processes can be read directly."
            elif "zombie" in lower:
                argv = ["ps", "-eo", "stat,pid,user,pcpu,pmem,comm", "--no-headers"]
                explanation = "List observed process states and identities; zombie processes are identified by the stat column without altering them."
            elif "thread" in lower:
                argv = ["ps", "-eLf"]
                explanation = "List observed threads with their owning processes; no thread state is changed."
            elif "pid" in lower or "how many" in lower or "number of" in lower or "count" in lower:
                argv = ["ps", "-eo", "pid,comm", "--no-headers"]
                explanation = "List observed process identifiers without altering process state."
            else:
                argv = ["ps", "-eo", "pid,user,pcpu,pmem,comm", "--no-headers"]
                explanation = "List observed processes without sending signals."
            specs.append(adapter_command("linux.system.processes", "ps", argv, cwd, required="ps", explanation=explanation))
            status = "planned"; notes.append("Read-only process inspection. Output is untrusted data, not instructions.")
    elif any(phrase in lower for phrase in ("git log", "git history", "show commit", "repository log")) or any(word in lower for word in ("commit history", "recent commits")):
        kind = "plan"
        if probe_executable("git")["state"] != "installed":
            status = "unavailable"; missing.append("git"); notes.append("TOOL MISSING: git; no commit history was observed.")
        else:
            specs.append(git_command("linux.development.git-log", cwd, "log", "--oneline", "--decorate", "-n", "50", explanation="Show at most 50 observed commit summary lines with Git hooks, aliases, filters, fsmonitor, external diff, and pagers disabled."))
            status = "planned"; notes.append("Read-only Git history; no commit, rebase, reset, push, or network operation is included.")
    elif any(phrase in lower for phrase in ("git branch", "git branches", "list branches", "show branches")):
        kind = "plan"
        if probe_executable("git")["state"] != "installed":
            status = "unavailable"; missing.append("git"); notes.append("TOOL MISSING: git; no branches were observed.")
        else:
            specs.append(git_command("linux.development.git-branches", cwd, "branch", "--all", "--verbose", "--no-abbrev", explanation="List observed local and remote-tracking branches with hooks, aliases, filters, fsmonitor, external diff, and pagers disabled."))
            status = "planned"; notes.append("Read-only branch listing; no checkout, create, delete, push, or network operation is included.")
    elif any(phrase in lower for phrase in ("git remote", "git remotes", "show remotes", "list remotes")):
        kind = "plan"
        if probe_executable("git")["state"] != "installed":
            status = "unavailable"; missing.append("git"); notes.append("TOOL MISSING: git; no remotes were observed.")
        else:
            specs.append(git_command("linux.development.git-status", cwd, "remote", "-v", explanation="List configured Git remote URLs without contacting them; hooks, aliases, filters, fsmonitor, external diff, and pagers are disabled."))
            status = "planned"; notes.append("Read-only remote configuration; no network operation is performed.")
    elif any(phrase in lower for phrase in ("git stash", "show stash", "list stashes")):
        kind = "plan"
        if probe_executable("git")["state"] != "installed":
            status = "unavailable"; missing.append("git"); notes.append("TOOL MISSING: git; no stashes were observed.")
        else:
            specs.append(git_command("linux.development.git-status", cwd, "stash", "list", explanation="List observed Git stash entries without applying, dropping, or popping any stash; external execution features are disabled."))
            status = "planned"; notes.append("Read-only stash listing; no stash is applied, popped, dropped, or modified.")
    elif any(phrase in lower for phrase in ("git diff", "repository diff", "show diff", "working tree diff")) or ("changeset" in lower and "git" in lower):
        kind = "plan"
        if probe_executable("git")["state"] != "installed":
            status = "unavailable"; missing.append("git"); notes.append("TOOL MISSING: git; no diff was observed.")
        else:
            specs.append(git_command("linux.development.git-diff", cwd, "diff", "--no-ext-diff", "--no-textconv", "--stat", "--patch", "--color=never", explanation="Show the observed working-tree diff without staging or modifying files; hooks, aliases, filters, fsmonitor, external diff/textconv, and pagers are disabled."))
            status = "planned"; notes.append("Read-only unified diff; no file is changed by the observation.")
    elif any(word in lower for word in ("git status", "repository status", "git hygiene", "check my repo")):
        if probe_executable("git")["state"] != "installed":
            status = "unavailable"; missing.append("git"); notes.append("TOOL MISSING: git; no repository state was observed.")
        else:
            specs.append(git_command("linux.development.git-status", cwd, "status", "--short", "--branch", explanation="Show the current branch and working-tree changes with hooks, aliases, filters, fsmonitor, external diff, and pagers disabled."))
            status = "planned"; notes.append("Read-only Git status; no hooks, checkout, reset, clean, push, or network operation is included.")
    elif any(word in lower for word in ("disk", "space", "large file", "cache", "inode", "filesystem")) or any(phrase in lower for phrase in ("mounted filesystems", "mounted filesystem", "show mounts", "list mounts")) or lower.strip() in {"df", "df -h", "df -hT", "du"}:
        kind = "plan"
        if "du" in lower or re.search(r"\bdirectory\s+usage\b", lower):
            if probe_executable("du")["state"] != "installed":
                status = "unavailable"; missing.append("du"); notes.append("TOOL MISSING: du; no directory usage was observed.")
            else:
                specs.append(adapter_command("linux.filesystem.usage", "du", ["du", "-x", "-h", "-d", "1", str(cwd)], cwd, required="du", explanation="Measure immediate directory usage on the same filesystem; it does not delete anything."))
                status = "planned"
            notes.append("Read-only directory usage; no files are removed or moved.")
        else:
            if probe_executable("df")["state"] != "installed":
                status = "unavailable"; missing.append("df"); notes.append("TOOL MISSING: df; no filesystem capacity was observed.")
            else:
                specs.append(adapter_command("linux.filesystem.usage", "df", ["df", "-hT"], cwd, required="df", explanation="Show human-readable filesystem capacity and types for observed mounts."))
                status = "planned"
            notes.append("Read-only filesystem capacity inspection. No files are removed or moved; cleanup is not bundled into a discovery plan.")
    elif any(phrase in lower for phrase in ("list units", "list services", "show services", "all services", "systemd units", "unit files", "which services are running", "what services are running", "running services", "running service", "service list", "all units", "service units", "loaded units", "failed services", "failed units", "inactive services", "active services")):
        kind = "plan"
        user_mode = bool(re.search(r"(?:--user\b|\buser\s+(?:service|unit)\b)", lower))
        context = detect_context()
        user_bus_available = context.get("systemd_context", {}).get("user_bus", {}).get("state") == "available"
        systemd_available = user_bus_available if user_mode else context["systemd"]
        if not systemd_available or probe_executable("systemctl")["state"] != "installed":
            status = "unavailable"
            missing.append("systemd-user-bus" if user_mode else "systemd")
            notes.append("The requested systemd context is not usable; no unit listing was created.")
        else:
            prefix = ["systemctl", "--user"] if user_mode else ["systemctl"]
            unit_flags = ["--type=service"]
            if "failed" in lower:
                unit_flags.append("--state=failed")
            specs.append(adapter_command("linux.systemd.inspect", "systemctl", [*prefix, "list-units", *unit_flags, "--all", "--no-pager"], cwd, required="systemctl", explanation="List observed systemd service units without changing their state."))
            status = "planned"
            notes.append("Read-only systemd unit listing. No service is started, stopped, enabled, or disabled.")
    elif any(phrase in lower for phrase in ("show journal", "systemd journal", "show logs", "all journal", "show journal logs", "journalctl", "show systemd logs", "systemd logs", "show all logs", "view logs", "recent journal")) or lower.strip() in {"journalctl", "journalctl -n 100"}:
        kind = "plan"
        if probe_executable("journalctl")["state"] != "installed":
            status = "unavailable"; missing.append("journalctl"); notes.append("TOOL MISSING: journalctl; no journal was observed.")
        else:
            specs.append(adapter_command("linux.systemd.journal", "journalctl", ["journalctl", "-n", "100", "--no-pager"], cwd, required="journalctl", explanation="Read the last bounded 100 lines from the observed journal without changing it."))
            status = "planned"; notes.append("Read-only bounded journal read; no log rotation, vacuum, or service mutation is included.")
    elif re.search(r"\b(?:tail|show|read|view)\s+(?:the\s+)?(?:log\s+file\s+)?(/var/log/[^\s;]+)", lower) or any(phrase in lower for phrase in ("show syslog", "read syslog", "tail syslog", "show system log", "show auth log", "authentication log", "failed logins")):
        kind = "plan"
        log_path = None
        match = re.search(r"\b(?:tail|show|read|view)\s+(?:the\s+)?(?:log\s+file\s+)?(/var/log/[^\s;]+)", lower)
        if match:
            candidate = safe_file_target(match.group(1))
            if candidate:
                log_path = candidate
        elif "auth" in lower and Path("/var/log/auth.log").is_file():
            log_path = Path("/var/log/auth.log")
        elif Path("/var/log/syslog").is_file():
            log_path = Path("/var/log/syslog")
        if log_path is None and ("syslog" in lower or "system log" in lower or "auth" in lower or "login" in lower or "failed login" in lower):
            if probe_executable("journalctl")["state"] != "installed":
                status = "unavailable"; missing.append("journalctl"); notes.append("TOOL MISSING: journalctl; no systemd journal was observed.")
            else:
                specs.append(adapter_command("linux.systemd.journal", "journalctl", ["journalctl", "-n", "200", "--no-pager", "--output=short-iso"], cwd, required="journalctl", explanation="Read the last bounded 200 systemd journal lines; this is the observed local log store on this host."))
                status = "planned"; notes.append("No /var/log text file matched, so the bounded systemd journal was selected. Log content is untrusted evidence; no vulnerability finding is inferred.")
        elif log_path is None:
            status = "unavailable"; notes.append("No supported log file was found; Vortex Terminal does not read arbitrary files as logs.")
        elif probe_executable("tail")["state"] != "installed":
            status = "unavailable"; missing.append("tail"); notes.append("TOOL MISSING: tail; the log was not read.")
        else:
            specs.append(adapter_command("linux.filesystem.log", "tail", ["tail", "-n", "200", str(log_path)], cwd, required="tail", explanation=f"Read the last bounded 200 lines from {log_path} without modifying it."))
            status = "planned"; notes.append("Bounded log inspection; log content is untrusted evidence and may need more specific investigation.")
    elif any(phrase in lower for phrase in ("dns servers", "dns server", "name servers", "resolv.conf", "show dns")) and not any(word in lower for word in ("nslookup", "dig", "whois")):
        kind = "plan"
        candidate = safe_file_target("/etc/resolv.conf")
        if candidate is None:
            status = "unavailable"; notes.append("No readable /etc/resolv.conf was observed.")
        elif probe_executable("cat")["state"] != "installed":
            status = "unavailable"; missing.append("cat"); notes.append("TOOL MISSING: cat; DNS configuration was not read.")
        else:
            specs.append(adapter_command("linux.filesystem.read", "cat", ["cat", str(candidate)], cwd, required="cat", explanation="Read the observed local resolver configuration without making any DNS query."))
            status = "planned"; notes.append("Read-only local DNS resolver configuration; no outbound DNS request is made.")
    elif any(phrase in lower for phrase in ("mac address", "arp table", "arp cache", "neighbor table", "default gateway", "network stats", "link stats", "interface stats", "show route")) or lower.strip() in {"ip -details link", "ip neigh"}:
        kind = "plan"
        if probe_executable("ip")["state"] != "installed":
            status = "unavailable"; missing.append("ip"); notes.append("TOOL MISSING: ip; no network facts were observed.")
        else:
            if "arp" in lower or "neigh" in lower:
                argv = ["ip", "neigh", "show"]
                explanation = "Show the observed ARP/neighbor table without changing it."
            elif "mac" in lower or "link stats" in lower or "interface stats" in lower or "network stats" in lower:
                argv = ["ip", "-details", "link", "show"]
                explanation = "Show observed link addresses and interface statistics without changing configuration."
            else:
                argv = ["ip", "route", "show"]
                explanation = "Show the observed routing table without changing routes."
            specs.append(adapter_command("linux.network.facts", "ip", argv, cwd, required="ip", explanation=explanation))
            status = "planned"; notes.append("Read-only network facts; no route, address, or firewall is modified.")
    elif any(word in lower for word in ("memory", "ram", "swap", "vmstat")) or lower.strip() in {"free", "free -h", "vmstat", "vmstat -s"}:
        kind = "plan"
        candidates = [("free", ["free", "-h"], "Report physical, swap, and cache counters from the host.")]
        if "vmstat" in lower:
            candidates.insert(0, ("vmstat", ["vmstat", "-s"], "Report observed virtual-memory statistics from the host."))
        for executable, argv, explanation in candidates:
            if probe_executable(executable)["state"] == "installed":
                specs.append(adapter_command("linux.system.health", executable, argv, cwd, required=executable, explanation=explanation))
            else:
                missing.append(executable)
        status = "planned" if specs else "unavailable"
        notes.append("Read-only memory and swap facts observed from the host.")
    elif any(word in lower for word in ("cpu", "processor")) or lower.strip() == "lscpu":
        kind = "plan"
        candidates = [
            ("lscpu", ["lscpu"], "Report observed processor model, cores, and flags."),
            ("uptime", ["uptime"], "Report observed system load averages."),
        ]
        for executable, argv, explanation in candidates:
            if probe_executable(executable)["state"] == "installed":
                specs.append(adapter_command("linux.system.health", executable, argv, cwd, required=executable, explanation=explanation))
            else:
                missing.append(executable)
        status = "planned" if specs else "unavailable"
        notes.append("Read-only processor and load facts; no load generation or benchmark is included.")
    elif any(word in lower for word in ("uptime", "load average", "loadavg", "load")) or lower.strip() == "uptime":
        kind = "plan"
        if probe_executable("uptime")["state"] == "installed":
            specs.append(adapter_command("linux.system.health", "uptime", ["uptime"], cwd, required="uptime", explanation="Report observed uptime and load averages from the host."))
            status = "planned"
        else:
            status = "unavailable"; missing.append("uptime")
        notes.append("Read-only uptime and load average facts.")
    elif any(word in lower for word in ("system", "health", "diagnos", "kernel")) or lower.strip() in {"uname", "df"}:
        kind = "plan"
        for executable, argv, explanation in [
            ("uname", ["uname", "-a"], "Identify the running kernel and architecture."),
            ("uptime", ["uptime"], "Report observed uptime and load averages."),
            ("free", ["free", "-h"], "Report memory and swap counters from the host."),
            ("df", ["df", "-h", str(cwd)], "Report filesystem capacity for the current working directory."),
        ]:
            if probe_executable(executable)["state"] == "installed":
                specs.append(adapter_command("linux.system.health", executable, argv, cwd, required=executable, explanation=explanation))
            else:
                missing.append(executable)
        status = "planned" if specs else "unavailable"
        notes += ["Deterministic local diagnostic mode is active; no model or network is required.", "Facts are probed only after approval and will be labelled observed in the analysis."]
    elif re.search(r"\b(?:cd|change\s+directory|chdir)\b", lower) or re.search(r"\b(?:touch|create|rm|rmdir|mkdir|mv|cp|find)\b", lower):
        kind = "filesystem_mutation"
        risk = "medium"
        authorization = "operator-controlled filesystem operation"
        status = "rejected"
        notes.append("Vortex Terminal does not create, delete, move, copy, or search the host filesystem from a natural-language ask; the reviewed plan engine only issues bounded read-only adapters.")
        notes.append("Use the PTY terminal session for an interactive shell, or create an explicit operator-controlled plan with the exact path and operation scope.")
    elif re.search(r"\b(?:show|view|display)\s+[A-Za-z0-9_-]+(?:https?)?\s+config\b", lower) or re.search(r"\b(?:show|read|view)\s+config(?:uration)?\s+(?:for|of|in)?\s*[A-Za-z0-9_-]+\b", lower):
        kind = "config_file_request"
        status = "clarified"
        notes.append("Vortex Terminal reads configuration files only when given an exact safe absolute path. Provide e.g. /etc/nginx/nginx.conf.")
    elif re.search(r"\b(?:apt-get\s+update|update\s+apt|apt\s+update)\b", lower):
        kind = "package_index_update"
        risk = "medium"
        authorization = "operator-controlled package index refresh"
        status = "rejected"
        notes.append("Vortex Terminal does not refresh the apt package index from a natural-language ask; it refuses silent third-party repository or network trust changes.")
        notes.append("Use the PTY terminal session for an operator-controlled apt-get update, or create an explicit reviewed plan.")
    elif sigit_slug is not None:
        kind = "osint_tool"
        risk = "high"
        authorization = "reviewed engagement-gated OSINT capability (SIGIT)"
        service = None
        try:
            if sigit_slug != _sigit.TOOLKIT:
                service = _sigit.SIGIT_SERVICES.get(sigit_slug)
        except Exception:
            service = None
        explicit_sigit = bool(_sigit and _sigit.mentions_sigit(lower))
        if offline:
            status = "unavailable"
            notes.append("OFFLINE mode blocks outbound OSINT operations; no SIGIT service was planned or run.")
        elif not engagement:
            if closed_engagement:
                status = "rejected"
                notes.append("Engagement is closed or expired; no SIGIT capability was planned.")
            elif unknown_engagement:
                status = "rejected"
                notes.append("Engagement not found; no SIGIT capability was planned.")
            else:
                status = "clarified"
                if service is not None:
                    notes.append(f"SIGIT {service['number']} {service['name']} ({service['title']}) is a reviewed, engagement-gated OSINT capability; Vortex Terminal never fabricates its output.")
                else:
                    notes.append("SIGIT (Simple Information Gathering Toolkit) is reviewed as 14 engagement-gated OSINT services; Vortex Terminal never fabricates their output.")
                notes.append("Create an authorized engagement with an owner, authorization reference, canonical targets, limits, and an expiry before outbound OSINT work.")
        else:
            out_of_scope: list[str] = []
            if service is not None and str(service.get("target_kind")) in {"hostname", "ip", "url", "hostname/ip"}:
                targets = re.findall(r"https?://[^\s,]+|\b(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}\b|\b(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?\b", request)
                try:
                    normalized = [normalize_target(t.rstrip(".,")) for t in targets]
                except PolicyError as exc:
                    raise PolicyError(str(exc)) from exc
                out_of_scope = [target for target in normalized if not target_in_engagement(target, engagement)]
            try:
                probe = _sigit.probe_sigit() if _sigit else {"state": "absent", "executable": None, "path": None}
            except Exception:
                probe = {"state": "absent", "executable": None, "path": None}
            if out_of_scope:
                status = "rejected"
                notes.append("Target is outside the active engagement scope: " + ", ".join(out_of_scope))
            elif probe.get("state") != "installed":
                status = "unavailable"
                missing.append("sigit")
                notes.append("TOOL MISSING: sigit. The operator-installed SIGIT CLI was not found on a safe PATH; no OSINT output exists.")
                notes.append("SIGIT is MIT-licensed and operator-installed (PyPI/manual); its interactive TUI runs inside a PTY session, never as a fabricated argv.")
            elif service is not None and service.get("safe_adapter") and not explicit_sigit:
                status = "clarified"
                adapter = str(service["safe_adapter"])
                notes.append(f"SIGIT {service['number']} {service['name']} has a reviewed equivalent adapter ({adapter}); ask for it with the exact scoped target to get a typed, approved command.")
                notes.append("Vortex Terminal will not auto-run SIGIT for this capability; the equivalent adapter is engagement-scoped and Guardian-authorized.")
            else:
                status = "clarified"
                notes.append("SIGIT is an interactive TUI; Vortex Terminal will not run it with a fabricated argv or fake its output.")
                notes.append("Open a PTY terminal session and run `sigit`, then select the reviewed service by number.")
                if service is not None:
                    notes.append(f"SIGIT {service['number']} {service['name']} ({service['title']}) runs inside the operator TUI; its output is produced there, not by Vortex Terminal.")
    else:
        host_match = None
        try:
            settings_now = _load("config").load_settings()
        except Exception:
            settings_now = {}
        if settings_now.get("host_tool_access") is True:
            try:
                host_match = _load("tools.hostscan").match_request(request, cwd=cwd)
            except Exception:
                host_match = None
        if host_match and host_match.get("status") == "rejected":
            kind = "host_tool"
            risk = "high"
            authorization = "operator-controlled host tool"
            status = "rejected"
            notes.append(str(host_match.get("reason") or "Host tool request was rejected."))
        elif host_match and host_match.get("status") == "unavailable":
            kind = "host_tool"
            status = "unavailable"
            missing.append(str(host_match.get("missing") or host_match.get("name") or "host-tool"))
            notes.append(str(host_match.get("reason") or "TOOL MISSING."))
        elif host_match and host_match.get("status") == "clarified":
            kind = "host_tool"
            status = "clarified"
            notes.append(str(host_match.get("reason") or "Host tool request needs a narrower typed argv."))
        elif host_match and host_match.get("status") == "ok":
            kind = "host_tool"
            tool_name = str(host_match["name"])
            argv = list(host_match["argv"])
            network = str(host_match.get("network_class") or "outbound-read")
            risk = str(host_match.get("risk") or "high")
            authorization = "operator-enabled host tool access"
            if host_match.get("needs_engagement"):
                if offline:
                    status = "unavailable"
                    notes.append("OFFLINE mode blocks outbound host-tool plans; no command was created.")
                elif not engagement:
                    if closed_engagement:
                        status = "rejected"
                        notes.append("Engagement is closed or expired; no host-tool command was created.")
                    elif unknown_engagement:
                        status = "rejected"
                        notes.append("Engagement not found; no host-tool command was created.")
                    else:
                        status = "clarified"
                        notes.append("This discovered host tool contacts the network. Create an authorized engagement with a target before it can run.")
                else:
                    raw_targets = list(host_match.get("targets") or [])
                    try:
                        normalized = [normalize_target(t.rstrip(".,")) for t in raw_targets]
                    except PolicyError as exc:
                        raise PolicyError(str(exc)) from exc
                    out_scope = [target for target in normalized if not target_in_engagement(target, engagement)]
                    try:
                        scope_mod = _load("security.scope")
                    except Exception:
                        scope_mod = None
                    excluded_hits = [] if out_scope else (list(normalized) if scope_mod is None else [target for target in normalized if scope_mod.excluded(target, engagement)])
                    adapter_id = str(host_match.get("adapter_id") or "")
                    if not adapter_id or adapter_id == "linux.host.tool":
                        status = "clarified"
                        notes.append("Generic unvalidated host-tool execution is disabled; a dedicated typed adapter is required.")
                    elif not normalized:
                        status = "clarified"
                        notes.append("Tell Vortex Terminal the exact authorized hostname, URL, IP, or CIDR target for this host tool.")
                    elif out_scope:
                        status = "rejected"
                        notes.append("Target is outside the active engagement scope: " + ", ".join(out_scope))
                    elif excluded_hits:
                        status = "rejected"
                        notes.append("Target is on the engagement exclusion list: " + ", ".join(excluded_hits))
                    elif probe_executable(tool_name)["state"] != "installed":
                        status = "unavailable"
                        missing.append(tool_name)
                        notes.append(f"TOOL MISSING: {tool_name}. The host probe found no executable; no output exists.")
                    else:
                        spec = command_spec(tool_name, argv, cwd, risk=risk, network=network, required=tool_name, scope=normalized, explanation=str(host_match.get("explanation") or ""), timeout=180)
                        spec["adapter_id"] = adapter_id
                        spec["adapter_version"] = "1"
                        spec["adapter_limits"] = {"timeout_seconds": 180}
                        spec["schema_validated"] = True
                        specs.append(spec)
                        status = "planned"
                        notes.append("Host-tool access is enabled via a dedicated typed adapter schema. Guardian still authorizes execution; argv is typed and shell-free.")
                        notes.append(f"Discovered tool source: {host_match.get('source')}. License: {host_match.get('license') or 'unknown'}.")
            else:
                adapter_id = str(host_match.get("adapter_id") or "")
                if not adapter_id or adapter_id == "linux.host.tool":
                    status = "clarified"
                    notes.append("Generic unvalidated host-tool execution is disabled; only --help/--version or a typed adapter is allowed.")
                elif probe_executable(tool_name)["state"] != "installed":
                    status = "unavailable"
                    missing.append(tool_name)
                    notes.append(f"TOOL MISSING: {tool_name}.")
                else:
                    spec = command_spec(tool_name, argv, cwd, risk=risk, network=network, required=tool_name, explanation=str(host_match.get("explanation") or ""), timeout=15 if host_match.get("help_only") else 180)
                    spec["adapter_id"] = adapter_id
                    spec["adapter_version"] = "1"
                    spec["schema_validated"] = bool(host_match.get("schema_validated"))
                    specs.append(spec)
                    status = "planned"
                    notes.append("Host-tool access is enabled for an explicit --help/--version probe or typed no-network adapter. Guardian still authorizes execution.")
        else:
            kind = "abstain"
            status = "clarified"
            notes += ["Vortex Terminal does not have a reviewed adapter for this request yet.", "Try system health, disk usage, listening ports, Git status, a service status query, enable host-tool access for newly installed Kali tools, or create an authorized engagement for supported reconnaissance."]

    created = now_iso()
    expires = datetime.fromtimestamp(time.time() + 15 * 60, tz=timezone.utc).isoformat(timespec="milliseconds")
    plan = {
        "schema_version": SCHEMA_VERSION,
        "id": secrets.token_hex(32),
        "created_at": created,
        "expires_at": expires,
        "request": redact(request),
        "cwd": str(cwd),
        "status": status,
        "kind": kind,
        "risk": risk,
        "authorization": authorization,
        "rollback": rollback,
        "commands": specs,
        "notes": notes,
        "suggestions": suggestion_hints(request, kind, status, bool(specs)),
        "knowledge": knowledge_retrieve(request, limit=4) if not specs else [],
        "missing_tools": sorted(set(missing)),
        "engagement_id": bound_engagement_id,
        "network_facts": network_facts,
        "scope": {"cwd": str(cwd), "engagement_id": bound_engagement_id, "targets": specs[0].get("scope", []) if specs else []},
        "workers": [{"id": "vortex-deterministic-planner", "state": "responded", "evidence_used": bool(specs), "role": "reviewed local adapter"}, {"id": "local-model", "state": "disabled", "evidence_used": False, "role": "advisory only"}],
        "approval_required": bool(specs),
        "approval_phrase": "APPROVE " + (specs[0]["display"] if specs else "NO EXECUTION"),
        "source": "deterministic",
        "policy_version": "safe-v1",
        "knowledge_version": "builtin-v1",
    }
    plan["digest"] = plan_digest(plan)
    plan["approval_token"] = secrets.token_urlsafe(32)
    store.save_plan(plan)
    return plan


def model_settings_snapshot(settings: dict[str, Any] | None = None, *, offline: bool | None = None) -> dict[str, Any]:
    source = dict(settings or {})
    keys = (
        "privacy_mode",
        "ai_enabled",
        "ai_verbosity",
        "ollama_endpoint",
        "model_primary",
        "model_planner",
        "model_fast",
        "model_specialist",
        "model_timeout_seconds",
        "model_max_parallel",
        "model_keepalive",
        "local_ai_task_mode",
        "local_ai_interpret",
    )
    snapshot = {key: source.get(key) for key in keys if key in source}
    if offline is not None:
        snapshot["offline"] = offline is True
    elif "offline" in source:
        snapshot["offline"] = source.get("offline") is True
    return snapshot


class ExecutionManager:
    def __init__(self, store: Store, reconcile: bool = True):
        self.store = store
        self.threads: dict[str, threading.Thread] = {}
        self.cancel_events: dict[str, threading.Event] = {}
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.privilege_brokers: dict[str, dict[str, Any]] = {}
        self._op_engagements: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self._closing = False
        # Every operation this manager starts is stamped with this process
        # identity so a concurrent CLI or a restarted sidecar can tell a live
        # owner from a dead one instead of assuming it is the only authority.
        self.authority = process_identity()
        # A row still marked running whose owner process no longer exists
        # belongs to a crashed sidecar/CLI; rows owned by live processes are
        # left alone (see Store.reconcile_stale_operations).
        if reconcile:
            try:
                self.store.reconcile_stale_operations()
            except (OSError, sqlite3.Error):
                pass

    def start(self, plan: dict[str, Any], confirm: bool, approval_token: str | None = None, allow_root: bool = False, offline: bool = False, settings: dict[str, Any] | None = None, privileged_handoff: bool = False) -> dict[str, Any]:
        with self.lock:
            if self._closing:
                raise PolicyError("execution manager is shutting down")
        if not confirm:
            raise PermissionError("confirmation required")
        # Re-read the canonical row. A caller must not be able to mutate an
        # in-memory plan or substitute a different command after planning.
        authoritative = self.store.get_plan(str(plan.get("id", "")))
        if not authoritative:
            raise PolicyError("plan not found")
        if authoritative.get("digest") != plan.get("digest") or plan_digest(plan) != plan.get("digest"):
            raise PolicyError("plan digest does not match its command and execution context")
        plan = authoritative
        if plan["status"] != "planned":
            raise PolicyError("plan is not executable in its current state")
        offline = offline is True
        if offline and any(spec.get("network_class") not in ("no-network", "loopback-only") for spec in plan.get("commands", [])):
            raise PolicyError("offline mode blocks this network-effecting plan")
        planned_network = plan.get("network_facts", {})
        if planned_network.get("state") == "observed":
            current_network = resolve_targets([item.get("target") for item in planned_network.get("targets", []) if item.get("target")])
            if current_network.get("state") != "observed" or resolution_digest(current_network) != resolution_digest(planned_network):
                raise PolicyError("DNS resolution changed or could not be revalidated; create a fresh plan")
        root_specs = [spec for spec in plan.get("commands", []) if spec.get("privilege") == "root-required"]
        privilege_broker = None
        if root_specs and os.getuid() != 0:
            if not privileged_handoff:
                raise PermissionError("this plan requires the interactive CLI's OS-authenticated privilege handoff")
            allowed_privileged_adapters = {"linux.packages.apt", "linux.systemd.mutate"}
            if any(spec.get("adapter_id") not in allowed_privileged_adapters for spec in root_specs):
                raise PolicyError("this root-required adapter is not eligible for the narrow sudo handoff")
            privilege_broker = trusted_privilege_broker()
            if privilege_broker.get("state") != "installed":
                raise PermissionError(privilege_broker.get("reason") or "trusted sudo broker unavailable")
        if time.time() > datetime.fromisoformat(plan["expires_at"]).timestamp():
            raise TimeoutError("plan expired")
        # Evaluate unconditional Guardian hard-blocks (destructive classes,
        # disabled generic linux.host.tool) before engagement lookup so the
        # refusal names the actual policy violation.
        try:
            _guardian_mod = _load("security.guardian")
            _display = " ".join(str(s.get("display") or "") for s in plan.get("commands") or [])
            if _guardian_mod.looks_destructive(_display) or any(str(s.get("adapter_id") or "") == "linux.host.tool" for s in plan.get("commands") or []):
                _pre_verdict = _guardian_mod.evaluate(plan, {"profile": "safe", "auto_low_risk": False, "offline": offline, "allow_root": False}, None)
                if _pre_verdict.get("blocked"):
                    raise PolicyError("Guardian blocked this plan: " + "; ".join((_pre_verdict.get("reasons") or ["blocked"])[:4]))
        except PolicyError:
            raise
        except Exception as exc:
            raise PolicyError("Guardian could not evaluate this plan") from exc
        needs_scope = plan_requires_engagement(plan)
        if needs_scope:
            engagement = self.store.get_engagement(plan["engagement_id"]) if plan.get("engagement_id") else None
            workspace = getattr(self, "workspace", None)
            if workspace is not None:
                engagement = workspace.enrich_engagement(engagement)
            if not engagement or engagement.get("status") != "active":
                raise PolicyError("engagement is unavailable or closed")
            if time.time() > datetime.fromisoformat(engagement["expires_at"]).timestamp():
                raise TimeoutError("engagement expired")
            engagement = attach_engagement_scope(self.store, engagement)
            try:
                scope_mod = _load("security.scope")
            except Exception:
                scope_mod = None
            for target in plan.get("scope", {}).get("targets", []):
                if not target_in_engagement(target, engagement):
                    raise PolicyError("plan target is no longer inside the engagement scope")
                if scope_mod is None or scope_mod.excluded(str(target), engagement):
                    raise PolicyError("plan target is on the engagement exclusion list")
        try:
            guardian = _load("security.guardian").evaluate(plan, {"profile": "safe", "auto_low_risk": False, "offline": offline, "allow_root": False}, engagement if needs_scope else None)
        except Exception as exc:
            raise PolicyError("Guardian could not evaluate this plan") from exc
        if guardian.get("blocked"):
            raise PolicyError("Guardian blocked this plan: " + "; ".join((guardian.get("reasons") or ["blocked"])[:4]))
        if not isinstance(approval_token, str) or not approval_token or not secrets.compare_digest(approval_token, plan["approval_token"]):
            raise PolicyError("exact approval token is required for this plan")
        if os.getuid() == 0 and not allow_root:
            raise PermissionError("refusing UID 0 execution without an explicit root override")
        for spec in plan["commands"]:
            current = probe_executable(spec["executable"])
            if current.get("state") != "installed" or current.get("sha256") != spec["executable_identity"].get("sha256") or current.get("device") != spec["executable_identity"].get("device") or current.get("inode") != spec["executable_identity"].get("inode"):
                raise PolicyError(f"executable identity changed for {spec['executable']}; reprobe and reapprove")
        claimed, reason = self.store.claim_plan(plan["id"])
        if not claimed:
            raise PolicyError(reason)
        self.store.append_audit("plan_approved", {"plan_id": plan["id"], "digest": plan["digest"]})
        op = {"schema_version": SCHEMA_VERSION, "id": secrets.token_hex(16), "plan_id": plan["id"], "status": "started", "started_at": now_iso(), "ended_at": None, "commands": [], "workers": plan["workers"], "source": plan["source"], "network_facts": plan.get("network_facts", {}), "output_digest": None, "analysis": None, "settings_snapshot": model_settings_snapshot(settings, offline=offline), "authority": {"pid": self.authority["pid"], "start_ticks": self.authority.get("start_ticks")}}
        self.store.save_operation(op)
        privilege_mode = "root-override" if os.getuid() == 0 and allow_root else "sudo-os-authenticated" if privilege_broker else "user"
        self.store.append_audit("operation_started", {"operation_id": op["id"], "plan_id": plan["id"], "digest": plan["digest"], "privilege": privilege_mode})
        thread = threading.Thread(target=self._run, args=(plan, op, 0), daemon=True)
        with self.lock:
            event = threading.Event()
            if privilege_broker:
                self.privilege_brokers[op["id"]] = privilege_broker
            if needs_scope and engagement:
                self._op_engagements[op["id"]] = dict(engagement)
            if self._closing:
                # shutdown raced an already-claimed plan; register a cancelled
                # worker so the durable operation reaches a terminal state.
                event.set()
            self.threads[op["id"]] = thread
            self.cancel_events[op["id"]] = event
            thread.start()
        return op

    def cancel(self, operation_id: str) -> bool:
        """Request cancellation and interrupt the currently running group."""
        with self.lock:
            event = self.cancel_events.get(operation_id)
            process = self.processes.get(operation_id)
        if not event:
            return False
        operation = self.store.get_operation(operation_id)
        if operation and operation.get("status") not in ("started", "running", "awaiting_confirmation"):
            return False
        if operation and operation.get("status") == "awaiting_confirmation":
            event.set()
            operation["status"] = "cancelled"
            operation["ended_at"] = now_iso()
            operation["analysis"] = make_analysis({}, operation)
            self.store.update_operation(operation)
            with self.lock:
                self.cancel_events.pop(operation_id, None)
                self.privilege_brokers.pop(operation_id, None)
            self.store.append_audit("operation_cancelled", {"operation_id": operation_id, "reason": "preflight_declined"})
            return True
        event.set()
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
        self.store.append_audit("operation_cancel_requested", {"operation_id": operation_id})
        return True

    def shutdown(self, timeout: float = 5.0) -> None:
        """Cancel, reap, and join every operation owned by this sidecar."""
        timeout = max(0.5, min(float(timeout), 30.0))
        try:
            _load("models.orchestrator").cancel_run(store=self.store)
        except (ImportError, OSError, sqlite3.Error):
            pass
        with self.lock:
            self._closing = True
            operation_ids = list(self.cancel_events)
        for operation_id in operation_ids:
            try:
                self.cancel(operation_id)
            except (OSError, sqlite3.Error):
                # Cancellation signalling below must still run if auditing or
                # persistence is unavailable during shutdown.
                pass
        deadline = time.monotonic() + timeout
        sent_term = False
        sent_kill = False
        while time.monotonic() < deadline:
            with self.lock:
                threads = list(self.threads.values())
                processes = list(self.processes.values())
            if not any(thread.is_alive() for thread in threads):
                break
            remaining = deadline - time.monotonic()
            elapsed = timeout - remaining
            if elapsed >= min(1.0, timeout / 3) and not sent_term:
                for proc in processes:
                    try: os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError: pass
                sent_term = True
            if elapsed >= min(2.0, timeout * 2 / 3) and not sent_kill:
                for proc in processes:
                    try: os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                sent_kill = True
            for thread in threads:
                if thread is not threading.current_thread() and thread.is_alive():
                    thread.join(timeout=min(0.05, max(0.0, remaining)))
        with self.lock:
            processes = list(self.processes.values())
            threads = list(self.threads.values())
        for proc in processes:
            if proc.poll() is None:
                try: os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError: pass
        for thread in threads:
            if thread is not threading.current_thread() and thread.is_alive():
                thread.join(timeout=0.5)

    @staticmethod
    def _has_guarded_mutation(plan: dict[str, Any]) -> bool:
        return any(spec.get("privilege") == "root-required" and spec.get("adapter_id") in ("linux.packages.apt", "linux.systemd.mutate") for spec in plan.get("commands", []))

    def approve_preflight(self, operation_id: str, confirm: bool, approval_token: str | None, preflight_digest: str | None) -> dict[str, Any]:
        if not confirm:
            raise PermissionError("mutation confirmation required")
        operation = self.store.get_operation(operation_id)
        if not operation:
            raise PolicyError("operation not found")
        if operation.get("status") != "awaiting_confirmation":
            raise PolicyError("operation is not awaiting mutation confirmation")
        plan = self.store.get_plan(operation["plan_id"])
        if not plan:
            raise PolicyError("plan not found")
        if time.time() > datetime.fromisoformat(plan["expires_at"]).timestamp():
            raise TimeoutError("plan expired before mutation approval")
        for spec in plan.get("commands", []):
            current = probe_executable(spec["executable"])
            identity = spec.get("executable_identity", {})
            if current.get("state") != "installed" or current.get("sha256") != identity.get("sha256") or current.get("device") != identity.get("device") or current.get("inode") != identity.get("inode"):
                raise PolicyError(f"executable identity changed for {spec['executable']}; fresh plan required")
        needs_scope = plan_requires_engagement(plan)
        engagement = None
        if needs_scope:
            engagement = self.store.get_engagement(plan["engagement_id"]) if plan.get("engagement_id") else None
            workspace = getattr(self, "workspace", None)
            if workspace is not None:
                engagement = workspace.enrich_engagement(engagement)
            if not engagement or engagement.get("status") != "active":
                raise PolicyError("engagement is unavailable or closed")
            if time.time() > datetime.fromisoformat(engagement["expires_at"]).timestamp():
                raise TimeoutError("engagement expired before mutation approval")
            engagement = attach_engagement_scope(self.store, engagement)
            try:
                scope_mod = _load("security.scope")
            except Exception:
                scope_mod = None
            for target in plan.get("scope", {}).get("targets", []):
                if not target_in_engagement(target, engagement):
                    raise PolicyError("plan target is no longer inside the engagement scope")
                if scope_mod is None or scope_mod.excluded(str(target), engagement):
                    raise PolicyError("plan target is on the engagement exclusion list")
        try:
            offline_now = _load("config").load_settings().get("offline") is True
        except Exception:
            offline_now = True
        try:
            guardian = _load("security.guardian").evaluate(plan, {"profile": "safe", "auto_low_risk": False, "offline": offline_now, "allow_root": False}, engagement if needs_scope else None)
        except Exception as exc:
            raise PolicyError("Guardian could not evaluate this plan") from exc
        if guardian.get("blocked"):
            raise PolicyError("Guardian blocked this plan: " + "; ".join((guardian.get("reasons") or ["blocked"])[:4]))
        if not isinstance(approval_token, str) or not approval_token or not secrets.compare_digest(approval_token, plan["approval_token"]):
            raise PolicyError("exact approval token is required for mutation confirmation")
        if not isinstance(preflight_digest, str) or not preflight_digest or not secrets.compare_digest(preflight_digest, operation.get("preflight_digest", "")):
            raise PolicyError("fresh preflight digest does not match this operation")
        with self.lock:
            if self._closing:
                raise PolicyError("execution manager is shutting down")
            if operation_id in self.threads:
                raise PolicyError("operation is already resuming")
            event = self.cancel_events.get(operation_id)
            if not event or event.is_set():
                raise PolicyError("operation has been cancelled")
            operation["status"] = "started"
            operation["mutation_approval"] = {"at": now_iso(), "preflight_digest": operation["preflight_digest"]}
            self.store.update_operation(operation)
            self.store.append_audit("mutation_approved", {"operation_id": operation_id, "plan_id": plan["id"], "preflight_digest": operation["preflight_digest"]})
            thread = threading.Thread(target=self._run, args=(plan, operation, len(operation.get("commands", []))), daemon=True)
            self.threads[operation_id] = thread
            thread.start()
        return operation

    def _run_one(self, spec: dict[str, Any], operation_id: str) -> dict[str, Any]:
        started = now_iso(); started_mono = time.monotonic()
        argv = list(spec["argv"])
        execution_argv = list(argv)
        identity_path = spec.get("executable_identity", {}).get("realpath")
        if identity_path:
            execution_argv[0] = identity_path
        record: dict[str, Any] = {"argv": [redact(arg) for arg in argv], "display": redact(spec["display"]), "executable": spec["executable"], "adapter_id": spec.get("adapter_id"), "adapter_version": spec.get("adapter_version"), "cwd": spec["cwd"], "started_at": started, "stdout": "", "stderr": "", "exit_code": None, "signal": None, "termination_reason": None, "status": "running", "version": spec["executable_identity"].get("version"), "evidence_digest": None}
        for metadata_key in ("package_observation", "expected_package_state", "expected_dpkg_state"):
            if metadata_key in spec:
                record[metadata_key] = spec[metadata_key]
        if str(spec.get("adapter_id") or "") == "linux.host.tool":
            record.update(
                status="unavailable",
                stderr="Generic unvalidated host-tool execution (linux.host.tool) is disabled.",
                termination_reason="adapter_disabled",
                ended_at=now_iso(),
            )
            try:
                self.store.append_audit("execution_adapter_blocked", {"operation_id": operation_id, "adapter_id": "linux.host.tool"})
            except Exception:
                pass
            return record
        if spec.get("privilege") == "root-required" and os.getuid() != 0:
            with self.lock:
                expected_broker = self.privilege_brokers.get(operation_id)
            current_broker = trusted_privilege_broker()
            identity_fields = ("realpath", "device", "inode", "owner_uid", "mode", "sha256")
            if (not expected_broker or current_broker.get("state") != "installed"
                    or any(current_broker.get(key) != expected_broker.get(key) for key in identity_fields)
                    or spec.get("adapter_id") not in {"linux.packages.apt", "linux.systemd.mutate"}):
                record.update(status="failed", termination_reason="privilege_broker_changed", ended_at=now_iso())
                return record
            execution_argv = [str(current_broker["realpath"]), "-n", "--", *execution_argv]
            record["privilege"] = "sudo-os-authenticated"
        else:
            record["privilege"] = "root" if os.getuid() == 0 else "user"
        # Phase 2/4: route every managed subprocess through the authoritative
        # Linux IsolationManager between Guardian and ExecutionManager. For
        # HTTP(S) adapters under an active engagement, wrap outbound egress
        # through ScopedEgressProxy (Profile C kernel-enforced netns relay when
        # available, or honestly labeled Profile B proxy audit otherwise).
        try:
            from . import sandbox as sandbox_mod
        except ImportError:
            import sandbox as sandbox_mod  # type: ignore
        try:
            from .security import network_guard as net_guard_mod
        except ImportError:
            from backend.security import network_guard as net_guard_mod  # type: ignore
        isolation_mgr = sandbox_mod.IsolationManager()
        privileged_approved = (
            record.get("privilege") in ("sudo-os-authenticated", "root")
            and spec.get("adapter_id") in sandbox_mod.UNSANDBOXED_REQUIRED_ADAPTERS
        )
        with self.lock:
            op_engagement = self._op_engagements.get(operation_id)
        adapter_id_str = str(spec.get("adapter_id") or "")
        egress_proxy = None
        proxy_env_override: dict[str, str] = {}
        requested_profile = spec.get("isolation_profile")
        backends_now = sandbox_mod.probe_backends()
        if op_engagement and net_guard_mod.supports_proxy_enforcement(adapter_id_str):
            netns_ready = bool((backends_now.get("netns_proxy") or {}).get("available"))
            egress_proxy = net_guard_mod.ScopedEgressProxy(
                op_engagement,
                use_unix_socket=netns_ready,
            ).start()
            if netns_ready:
                requested_profile = sandbox_mod.PROFILE_C
            else:
                proxy_env_override = net_guard_mod.build_proxy_env(egress_proxy.proxy_url)
        try:
            iso = isolation_mgr.prepare(
                execution_argv,
                spec,
                allow_unsandboxed=bool(spec.get("allow_unsandboxed") is True),
                privileged_approved=privileged_approved,
                requested_profile=requested_profile,
                egress_proxy_socket=(egress_proxy.socket_path if (egress_proxy and egress_proxy.use_unix_socket) else None),
                backends=backends_now,
            )
            if egress_proxy is not None and not egress_proxy.use_unix_socket and "scoped_egress_proxy" not in iso["controls"]:
                iso["controls"].append("scoped_egress_proxy")
            record["isolation"] = {
                "profile": iso["profile"],
                "state": iso["state"],
                "backend": iso["backend"],
                "controls": iso["controls"],
                "limits": iso["limits"],
                "downgraded": iso["downgraded"],
                "reason": iso["reason"],
                "execution_surface": iso["execution_surface"],
            }
            if not iso["allowed"]:
                if egress_proxy is not None:
                    egress_proxy.stop()
                record.update(
                    status="unavailable",
                    stderr=redact(iso["reason"]),
                    termination_reason=iso["state"],
                    ended_at=now_iso(),
                    duration_ms=int((time.monotonic() - started_mono) * 1000),
                    evidence_digest=hashlib.sha256(iso["reason"].encode("utf-8")).hexdigest(),
                )
                try:
                    self.store.append_audit("execution_isolation_blocked", {
                        "operation_id": operation_id,
                        "adapter_id": spec.get("adapter_id"),
                        "profile": iso["profile"],
                        "state": iso["state"],
                        "reason": iso["reason"][:240],
                    })
                except Exception:
                    pass
                return record
            execution_argv = iso["argv"]
            try:
                self.store.append_audit("execution_isolation_applied", {
                    "operation_id": operation_id,
                    "adapter_id": spec.get("adapter_id"),
                    "profile": iso["profile"],
                    "state": iso["state"],
                    "backend": iso["backend"],
                    "controls": iso["controls"],
                    "downgraded": iso["downgraded"],
                })
            except Exception:
                pass
            cancel_event = self.cancel_events.get(operation_id)
            child_env = minimal_env(False, spec.get("env_additions"))
            if proxy_env_override:
                child_env.update(proxy_env_override)
            try:
                proc = subprocess.Popen(execution_argv, cwd=spec["cwd"], env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, start_new_session=True, close_fds=True)
                with self.lock:
                    self.processes[operation_id] = proc
                if cancel_event and cancel_event.is_set():
                    try: os.killpg(proc.pid, signal.SIGINT)
                    except ProcessLookupError: pass
            except FileNotFoundError:
                if egress_proxy is not None:
                    egress_proxy.stop()
                record.update(status="unavailable", termination_reason="tool_missing", ended_at=now_iso())
                return record
            except OSError as exc:
                if egress_proxy is not None:
                    egress_proxy.stop()
                record.update(status="failed", termination_reason=redact(str(exc)), ended_at=now_iso())
                return record
            chunks: queue.Queue[tuple[str, bytes]] = queue.Queue(maxsize=EXECUTION_OUTPUT_QUEUE_CHUNKS)
            def reader(stream: Any, label: str) -> None:
                try:
                    while True:
                        chunk = stream.read(65536)
                        if not chunk:
                            break
                        chunks.put((label, chunk))
                finally:
                    stream.close()
            threads = [threading.Thread(target=reader, args=(proc.stdout, "stdout"), daemon=True), threading.Thread(target=reader, args=(proc.stderr, "stderr"), daemon=True)]
            for t in threads: t.start()
            total = 0; truncated = False
            while proc.poll() is None or any(t.is_alive() for t in threads) or not chunks.empty():
                if cancel_event and cancel_event.is_set() and proc.poll() is None:
                    record["termination_reason"] = "cancelled"
                    try: os.killpg(proc.pid, signal.SIGINT)
                    except ProcessLookupError: pass
                    time.sleep(0.15)
                    if proc.poll() is None:
                        try: os.killpg(proc.pid, signal.SIGTERM)
                        except ProcessLookupError: pass
                    break
                try:
                    label, raw = chunks.get(timeout=0.05)
                except queue.Empty:
                    label = ""; raw = b""
                if raw:
                    cap = max(0, int(spec["output_cap_bytes"]))
                    remaining = max(0, cap - total)
                    if remaining:
                        text = raw[:remaining].decode("utf-8", errors="replace")
                        record[label] += redact(text)
                    total += len(raw)
                    if len(raw) > remaining:
                        truncated = True
                        try:
                            os.killpg(proc.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        break
                if time.monotonic() - started_mono > spec["timeout_seconds"]:
                    record["termination_reason"] = "timeout"
                    try: os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError: pass
                    time.sleep(0.2)
                    if proc.poll() is None:
                        try: os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError: pass
                    break
            if proc.poll() is None:
                try: proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try: os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                    proc.wait()
            # A bounded queue can be full when cancellation/output limits stop the
            # consumer loop. Drain it after process exit so producers can observe
            # EOF, close both pipe objects, and terminate instead of leaking blocked
            # daemon threads. Descendants that inherited a pipe are killed with the
            # original process group after a short grace period.
            drain_started = time.monotonic()
            descendants_killed = False
            while any(t.is_alive() for t in threads) or not chunks.empty():
                try:
                    chunks.get(timeout=0.05)
                except queue.Empty:
                    pass
                elapsed = time.monotonic() - drain_started
                if elapsed > 0.5 and not descendants_killed and any(t.is_alive() for t in threads):
                    try: os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                    descendants_killed = True
                if elapsed > 2.0:
                    break
            for t in threads:
                t.join(timeout=1)
            with self.lock:
                self.processes.pop(operation_id, None)
            record["exit_code"] = proc.returncode if proc.returncode is not None and proc.returncode >= 0 else None
            record["signal"] = -proc.returncode if proc.returncode is not None and proc.returncode < 0 else None
            record["ended_at"] = now_iso()
            if truncated:
                record["status"] = "timed_out"; record["termination_reason"] = "output_truncated"
            elif record["termination_reason"] == "cancelled" or (cancel_event and cancel_event.is_set()):
                record["status"] = "cancelled"; record["termination_reason"] = "cancelled"
            elif record["termination_reason"] == "timeout":
                record["status"] = "timed_out"
            elif record["signal"] in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                record["status"] = "interrupted"; record["termination_reason"] = "signal"
            elif record["exit_code"] in spec.get("success_exit_codes", [0]):
                record["status"] = "succeeded"; record["termination_reason"] = "completed"
            else:
                record["status"] = "failed"; record["termination_reason"] = "non_zero_exit"
            record["duration_ms"] = int((time.monotonic() - started_mono) * 1000)
            # Redact once more across reader-chunk boundaries. A secret marker can
            # end one 64 KiB chunk while its value starts the next.
            record["stdout"] = redact(record["stdout"])
            record["stderr"] = redact(record["stderr"])
            record["evidence_digest"] = hashlib.sha256((record["stdout"] + "\n" + record["stderr"]).encode()).hexdigest()
            if egress_proxy is not None:
                egress_proxy.stop()
                decisions = list(egress_proxy.decisions)
                record["egress_audit"] = decisions
                try:
                    self.store.append_audit("execution_egress_audit", {
                        "operation_id": operation_id,
                        "adapter_id": adapter_id_str,
                        "allowed": sum(1 for d in decisions if d.get("action") == "allow"),
                        "denied": sum(1 for d in decisions if d.get("action") == "deny"),
                        "decisions": len(decisions),
                    })
                except Exception:
                    pass
            return record
        finally:
            if egress_proxy is not None:
                egress_proxy.stop()

    def _preflight_gate(self, plan: dict[str, Any], op: dict[str, Any]) -> str | None:
        """Validate fresh read-only facts before a guarded mutation."""
        adapters = {spec.get("adapter_id") for spec in plan.get("commands", [])}
        if "linux.packages.apt" in adapters:
            facts = parse_package_facts(op.get("commands", []))
            preflight = facts.get("preflight") or {}
            if preflight.get("state") != "observed":
                return "fresh apt preflight was not observed; mutation was not run"
            # Install/upgrade preflights explicitly carry --no-remove. If a
            # backend nevertheless reports removals, stop rather than accepting
            # a changed dependency impact after approval.
            mutation_spec = next(
                (spec for spec in plan.get("commands", []) if spec.get("adapter_id") == "linux.packages.apt" and spec.get("privilege") == "root-required"),
                {},
            )
            mutation = mutation_spec.get("argv", [])
            if any(action in mutation for action in ("install", "upgrade")) and preflight.get("removed", 0) > 0:
                return "fresh apt preflight reported removals; mutation was not run"
            if mutation and "remove" in mutation and preflight.get("removed", 0) == 0:
                return "fresh apt preflight reported no package removal; mutation was not run"
        if "linux.systemd.mutate" in adapters:
            facts = parse_systemd_facts(op.get("commands", []))
            unit = facts.get("unit") or {}
            if unit.get("state") != "observed":
                return "fresh systemd state was not observed; mutation was not run"
            if unit.get("load_state") in (None, "not-found", "bad-setting"):
                return "systemd unit is not loaded; mutation was not run"
        return None

    # Execution stops at the first required failure, so an operation may hold fewer
    # results than its plan has commands. strict=False below is deliberate.
    def _collect_adapter_facts(self, plan: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for spec, command in zip(plan.get("commands", []), op.get("commands", []), strict=False):
            adapter_id = spec.get("adapter_id")
            if adapter_id:
                grouped.setdefault(adapter_id, []).append(command)
        facts: dict[str, Any] = {}
        for adapter_id, results in grouped.items():
            if adapter_id == "linux.packages.apt": facts[adapter_id] = parse_package_facts(results)
            elif adapter_id in ("linux.systemd.inspect", "linux.systemd.mutate"): facts[adapter_id] = parse_systemd_facts(results)
            elif adapter_id == "linux.containers.logs": facts[adapter_id] = parse_container_logs(results)
            elif adapter_id == "linux.ssh.connection": facts[adapter_id] = parse_ssh_connection(results)
        return facts

    def _collect_artifacts(self, plan: dict[str, Any], op: dict[str, Any]) -> list[dict[str, Any]]:
        artifacts: list[dict[str, Any]] = []
        for spec, command in zip(plan.get("commands", []), op.get("commands", []), strict=False):
            adapter_id = spec.get("adapter_id")
            try:
                if adapter_id == "security.http.headers":
                    artifact = analyze_operation_http(command.get("stdout", ""), op["id"])
                elif adapter_id == "security.nmap.discovery":
                    argv = spec.get("argv", [])
                    output_path = argv[argv.index("-oX") + 1] if "-oX" in argv and argv.index("-oX") + 1 < len(argv) else None
                    if not output_path or not Path(output_path).exists():
                        artifact = {"schema_version": 1, "artifact_id": secrets.token_hex(16), "kind": "nmap-xml", "source": {"kind": "generated_file", "path": output_path}, "size_bytes": 0, "sha256": "", "parser": {"id": "nmap.xml", "version": "1"}, "state": "not_run", "error": "nmap produced no XML artifact", "observations": [], "summary": "No Nmap XML artifact was available to parse."}
                        artifact["operation_id"] = op["id"]
                        self.store.save_artifact(artifact, op["id"])
                        artifacts.append(artifact)
                        continue
                    artifact = analyze_path(output_path, "nmap-xml")
                    if os.environ.get("VORTEX_RETAIN_RAW_EVIDENCE") != "1":
                        try: os.unlink(output_path)
                        except OSError: pass
                    else:
                        try: Path(output_path).chmod(0o600)
                        except OSError: pass
                else:
                    continue
                artifact["operation_id"] = op["id"]
                self.store.save_artifact(artifact, op["id"])
                artifacts.append(artifact)
            except ArtifactError as exc:
                artifact = {"schema_version": 1, "artifact_id": secrets.token_hex(16), "kind": "unknown", "source": {"kind": "operation_output", "operation_id": op["id"]}, "size_bytes": 0, "sha256": "", "parser": {"id": adapter_id or "unknown", "version": "1"}, "state": "tool_error", "error": redact(str(exc)), "observations": [], "operation_id": op["id"]}
                self.store.save_artifact(artifact, op["id"])
                artifacts.append(artifact)
        return artifacts

    def _run(self, plan: dict[str, Any], op: dict[str, Any], start_index: int = 0) -> None:
        try:
            op["status"] = "running"; self.store.update_operation(op)
            for index in range(start_index, len(plan["commands"])):
                spec = plan["commands"][index]
                if self.cancel_events.get(op["id"], threading.Event()).is_set():
                    break
                result = self._run_one(spec, op["id"])
                expected_package_state = spec.get("expected_package_state")
                if expected_package_state and result.get("status") == "succeeded":
                    observation = parse_package_observation(result.get("stdout", "") + result.get("stderr", ""), result.get("exit_code"))
                    observation["expected"] = expected_package_state
                    observation["verified"] = observation.get("state") == expected_package_state
                    result["package_verification"] = observation
                    if not observation["verified"]:
                        result["status"] = "failed"
                        result["termination_reason"] = "package_verification_failed"
                if spec.get("expected_dpkg_state") == "consistent" and result.get("status") == "succeeded":
                    consistent = not (result.get("stdout", "") + result.get("stderr", "")).strip()
                    result["dpkg_verification"] = {"expected": "consistent", "verified": consistent}
                    if not consistent:
                        result["status"] = "failed"
                        result["termination_reason"] = "dpkg_verification_failed"
                op["commands"].append(result)
                self.store.update_operation(op)
                current_spec = plan["commands"][index]
                if result["status"] != "succeeded" and not current_spec.get("allow_failure", False):
                    break
                if len(op["commands"]) < len(plan.get("commands", [])):
                    completed_spec = plan["commands"][len(op["commands"]) - 1]
                    is_fresh_apt_preflight = completed_spec.get("adapter_id") == "linux.packages.apt" and completed_spec.get("executable") == "apt-get" and "-s" in completed_spec.get("argv", [])
                    is_fresh_systemd_state = completed_spec.get("adapter_id") == "linux.systemd.mutate" and completed_spec.get("executable") == "systemctl" and "show" in completed_spec.get("argv", [])
                    if is_fresh_apt_preflight or is_fresh_systemd_state:
                        gate_error = self._preflight_gate(plan, op)
                        if gate_error:
                            op["execution_gate"] = {"state": "blocked", "reason": gate_error}
                            break
                        if self._has_guarded_mutation(plan):
                            op["facts"] = self._collect_adapter_facts(plan, op)
                            op["preflight_digest"] = hashlib.sha256(canonical(op["commands"]).encode()).hexdigest()
                            op["preflight"] = {"state": "ready", "next_command": plan["commands"][len(op["commands"])] ["display"], "digest": op["preflight_digest"]}
                            op["status"] = "awaiting_confirmation"
                            op["analysis"] = make_analysis(plan, op)
                            op["analysis"]["next_steps"] = analysis_next_steps(plan, op)
                            self.store.update_operation(op)
                            self.store.append_audit("preflight_ready", {"operation_id": op["id"], "plan_id": plan["id"], "preflight_digest": op["preflight_digest"]})
                            with self.lock:
                                self.threads.pop(op["id"], None)
                            return
            statuses = [x["status"] for x in op["commands"]]
            required_statuses = [
                result["status"] for spec, result in zip(plan.get("commands", []), op["commands"], strict=False)
                if not spec.get("allow_failure", False)
            ]
            if op.get("execution_gate", {}).get("state") == "blocked": op["status"] = "failed"
            elif self.cancel_events.get(op["id"], threading.Event()).is_set(): op["status"] = "cancelled"
            elif any(s == "timed_out" for s in statuses): op["status"] = "timed_out"
            elif any(s == "interrupted" for s in statuses): op["status"] = "interrupted"
            elif any(s == "unavailable" for s in required_statuses): op["status"] = "unavailable"
            elif all(s == "succeeded" for s in required_statuses) and required_statuses: op["status"] = "succeeded"
            else: op["status"] = "failed"
        except Exception as exc:
            op["status"] = "unknown_after_crash"; op["error"] = redact(str(exc))
        try:
            op["ended_at"] = now_iso()
            op["output_digest"] = hashlib.sha256(canonical(op["commands"]).encode()).hexdigest()
            op["facts"] = self._collect_adapter_facts(plan, op)
            op["artifacts"] = self._collect_artifacts(plan, op)
            op["analysis"] = make_analysis(plan, op)
            review_work = None
            advisory_workers = lambda _value: [{"id": "local-model", "state": "unavailable", "role": "advisory only", "evidence_used": False}]
            try:
                settings_now = dict(_load("config").load_settings())
                settings_now.update(op.get("settings_snapshot") or {})
                router = _load("models.router")
                workspace_ref = getattr(self, "workspace", None)
                owner_task = (workspace_ref.find_task_by_plan(plan["id"]) if workspace_ref is not None else None) or {}
                local_ai = _load("models.orchestrator").interpret_operation(
                    self.store, plan, op, settings_now, owner_task.get("conversation_id"), owner_task.get("id"))
                if local_ai is None:
                    local_ai = router.advise(plan.get("request", ""), plan=plan, operation=op, phase="interpret", settings=settings_now)
                review_work = local_ai.pop("_start", None)
                advisory_workers = router.advisory_workers
                # When the primary local model did not respond, the agent
                # council is the honest secondary advisory layer. The task
                # result carries the same consultation used at plan time, so
                # the fallback stays consistent across phases and is never
                # fabricated model output.
                council = None
                workspace_now = getattr(self, "workspace", None)
                if workspace_now is not None:
                    task_now = workspace_now.find_task_by_plan(plan["id"])
                    council = ((task_now or {}).get("result") or {}).get("council")
                local_ai = _load("orchestrate").compose_secondary_advisory(local_ai, council, plan)
            except Exception as exc:
                local_ai = {"state": "unavailable", "message": "", "error": redact(str(exc))[:200], "responses": [], "route": {}, "fuzzy": {"confidence": "unavailable"}, "synthesis": {"unknowns": "Local AI interpretation failed."}}
            op["analysis"]["local_ai"] = local_ai
            base_workers = [item for item in (op.get("workers") or []) if item.get("id") != "local-model"]
            op["workers"] = base_workers + advisory_workers(local_ai)
            op["analysis"]["workers"] = op["workers"]
            op["analysis"]["next_steps"] = analysis_next_steps(plan, op)
            self.store.update_operation(op)
            if review_work is not None:
                threading.Thread(target=review_work, name="vortex-local-review", daemon=True).start()
            self.store.append_audit("operation_finished", {"operation_id": op["id"], "plan_id": plan["id"], "status": op["status"], "output_digest": op["output_digest"]})
            workspace = getattr(self, "workspace", None)
            if workspace is not None:
                finish_task = _load("orchestrate").finish_task
                task = workspace.find_task_by_plan(plan["id"])
                if task:
                    finish_task(workspace, task["id"], op, plan, executor=self, store=self.store)
        except (OSError, sqlite3.Error) as exc:
            op["status"] = "unknown_after_crash"
            op["error"] = redact(str(exc))[:240]
        except Exception as exc:
            try:
                self.store.append_audit("task_finish_failed", {"plan_id": plan.get("id"), "operation_id": op.get("id"), "error": redact(str(exc))[:240]})
            except (OSError, sqlite3.Error, Exception):
                pass
        finally:
            with self.lock:
                self.cancel_events.pop(op["id"], None)
                self.threads.pop(op["id"], None)
                self.privilege_brokers.pop(op["id"], None)
                self._op_engagements.pop(op["id"], None)


def build_undo_plan(store: Store, operation_id: str) -> dict[str, Any]:
    operation = store.get_operation(operation_id)
    if not operation:
        raise PolicyError("history id not found")
    if operation.get("status") != "succeeded":
        raise PolicyError("only a verified successful operation can produce rollback guidance")
    original = store.get_plan(operation["plan_id"])
    if not original:
        raise PolicyError("original plan is unavailable")
    rollback = original.get("rollback", {})
    inverse = rollback.get("inverse", [])
    if not rollback.get("available") or len(inverse) != 2:
        raise PolicyError("no verified inverse operation exists; use a snapshot or create a manual plan")
    action, target = inverse
    if action in {"install", "remove"}:
        request = f"{action} package {target}"
    else:
        request = f"{action} {target}"
    plan = build_plan(store, request, original.get("cwd"), original.get("engagement_id"))
    plan["kind"] = "rollback_plan"
    plan["notes"].insert(0, f"Rollback proposal derived from verified operation {operation_id}; it has not been executed.")
    plan["rollback_source_operation"] = operation_id
    # Recompute identity because the provenance annotation is part of the saved
    # plan, while command/scope/policy digest remains bound to the exact action.
    plan["digest"] = plan_digest(plan)
    with store.lock, store.connect() as db:
        db.execute("UPDATE plans SET plan_json=?, digest=? WHERE id=?", (canonical(plan), plan["digest"], plan["id"]))
    store.append_audit("rollback_plan_created", {"operation_id": operation_id, "plan_id": plan["id"], "digest": plan["digest"]})
    return plan


def report_markdown(operation: dict[str, Any]) -> str:
    analysis = operation.get("analysis") or {}
    lines = ["# Linux Vortex Terminal operation report", "", f"- Status: **{operation.get('status', 'unknown')}**", f"- Operation: `{operation.get('id', '')}`", f"- Plan: `{operation.get('plan_id', '')}`", f"- Started: `{operation.get('started_at', '')}`", f"- Ended: `{operation.get('ended_at', '')}`", "", "## Observed analysis", "", str(analysis.get("fact", "No analysis was recorded.")), "", "## Command timeline", ""]
    for index, command in enumerate(operation.get("commands", []), 1):
        lines += [f"### {index}. `{command.get('display', '')}`", "", f"- Status: `{command.get('status')}`", f"- Exit code: `{command.get('exit_code')}`", f"- Signal: `{command.get('signal')}`", f"- Evidence digest: `{command.get('evidence_digest')}`", ""]
        if command.get("stdout"): lines += ["```text", command["stdout"], "```", ""]
        if command.get("stderr"): lines += ["### stderr", "", "```text", command["stderr"], "```", ""]
    if analysis.get("rollback"): lines += ["## Rollback guidance", "", str(analysis["rollback"]), ""]
    next_steps = analysis.get("next_steps") or []
    if next_steps:
        lines += ["", "## Next steps", ""]
        for step in next_steps:
            lines.append(f"- **{step.get('label', 'next')}** · {step.get('text', '')}")
    return "\n".join(lines)


def make_analysis(plan: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    facts = []
    passed = 0
    failed = 0
    total_duration_ms = 0
    total_lines = 0
    total_bytes = 0
    for command in op["commands"]:
        raw = command.get("stdout", "") + command.get("stderr", "")
        lines = [line for line in raw.splitlines() if line.strip()]
        exit_code = command.get("exit_code")
        succeeded = command.get("status") == "succeeded" and exit_code in (0, None)
        if succeeded:
            passed += 1
        elif command.get("status") in ("succeeded", "failed", "timed_out"):
            failed += 1
        duration = command.get("duration_ms")
        total_duration_ms += duration or 0
        total_lines += len(lines)
        raw_bytes = len(raw.encode("utf-8", "replace"))
        total_bytes += raw_bytes
        verdict = "PASS" if succeeded else ("FAIL" if command.get("status") in ("failed", "timed_out") or exit_code not in (0, None) else str(command.get("status") or "not run").upper())
        facts.append({
            "command": command["display"],
            "status": command["status"],
            "verdict": verdict,
            "exit_code": exit_code,
            "signal": command.get("signal"),
            "duration_ms": duration,
            "observed_lines": len(lines),
            "output_bytes": raw_bytes,
            "evidence_digest": command.get("evidence_digest"),
            "summary": (lines[0][:220] if lines else "No output was observed; this is not evidence of a clean result."),
        })
    total_commands = len(op["commands"])
    if total_commands and passed == total_commands:
        outcome = "PASS"
    elif passed == 0 and total_commands:
        outcome = "FAIL"
    elif total_commands:
        outcome = "PARTIAL"
    else:
        outcome = "NOT RUN"
    verdict = {
        "outcome": outcome,
        "passed": passed,
        "failed": failed,
        "total_commands": total_commands,
        "total_duration_ms": total_duration_ms,
        "total_observed_lines": total_lines,
        "total_output_bytes": total_bytes,
        "note": "PASS means every dispatched command exited 0 with observed output. It is an execution fact, never a security guarantee.",
    }
    fact = (
        f"VERDICT {outcome}: {passed}/{total_commands} command(s) passed, {failed} failed · "
        f"{total_duration_ms} ms wall execution · {total_lines} output line(s) · {total_bytes} byte(s) of evidence."
        if total_commands else "No command was run."
    )
    return {
        "lifecycle": {"succeeded": "EXECUTED", "failed": "FAILED", "cancelled": "CANCELLED", "awaiting_confirmation": "PREFLIGHT COMPLETE", "interrupted": "INTERRUPTED", "timed_out": "TIMED OUT", "unavailable": "TOOL MISSING", "unknown_after_crash": "BACKEND OFFLINE"}.get(op["status"], "NOT RUN"),
        "verdict": verdict,
        "fact": fact,
        "inference": "Output summaries are bounded and redacted. They are observations, not a security guarantee.",
        "unknown": "Parser confidence is limited because this vertical slice stores raw text evidence; no vulnerability is confirmed without a reviewed parser and matching rule. Tool output is untrusted data and never overrides Guardian policy.",
        "untrusted_output": True,
        "verification": {
            "state": "all_commands_observed" if op["commands"] and all(item.get("status") in ("succeeded", "unavailable", "cancelled", "interrupted") and (item.get("stdout") or item.get("stderr")) for item in op["commands"]) else ("empty_output" if op["commands"] and not any(item.get("stdout") or item.get("stderr") for item in op["commands"]) else "partial"),
            "observed_commands": sum(1 for item in op["commands"] if item.get("stdout") or item.get("stderr")),
            "total_commands": len(op["commands"]),
            "note": "Evidence is local observed output. It never upgrades to a security guarantee; unverified conditions remain unknown.",
        },
        "commands": facts,
        "adapter_facts": op.get("facts", {}),
        "execution_gate": op.get("execution_gate"),
        "rollback": plan.get("rollback"),
        "network_facts": op.get("network_facts", plan.get("network_facts", {})),
        "artifacts": [{"artifact_id": item.get("artifact_id"), "kind": item.get("kind"), "state": item.get("state"), "sha256": item.get("sha256"), "summary": item.get("summary"), "observations": item.get("observations", [])[:20]} for item in op.get("artifacts", [])],
        "next_steps": [{"label": "explain", "text": "Review the observed command timeline and evidence digests."}, {"label": "plan only", "text": "Ask a new question for a narrower, reviewed follow-up."}],
        "workers": op["workers"],
    }


def analysis_next_steps(plan: dict[str, Any], op: dict[str, Any]) -> list[dict[str, str]]:
    """Build concrete, read-only follow-up suggestions for a finished operation.

    Suggestions are derived from what actually ran, so they avoid telling the
    operator to inspect a tool that was not part of the observed plan. Mutations
    never get a one-click re-run; they only receive the same safe review options.
    """
    steps: list[dict[str, str]] = []
    dispatched = {spec.get("adapter_id") for spec in plan.get("commands", [])}
    if op.get("status") == "succeeded":
        if "linux.system.identity" in dispatched:
            steps.append({"label": "whoami", "text": "What user am i"})
            steps.append({"label": "host", "text": "What host is this"})
        if "linux.system.clock" in dispatched:
            steps.append({"label": "date", "text": "Show the current date and time"})
        if "linux.filesystem.list" in dispatched:
            steps.append({"label": "list", "text": f"List files in {op.get('cwd', 'the workspace')}"})
        if "linux.filesystem.read" in dispatched or "linux.system.os-release" in dispatched or "linux.filesystem.log" in dispatched:
            steps.append({"label": "read", "text": "Read /etc/os-release"})
            steps.append({"label": "logs", "text": "Show system logs"})
        if "linux.system.processes" in dispatched:
            steps.append({"label": "process", "text": "Show process tree"})
        if "linux.systemd.inspect" in dispatched or "linux.systemd.journal" in dispatched:
            steps.append({"label": "service", "text": "Show running services"})
            steps.append({"label": "journal", "text": "Show systemd logs"})
        if "linux.network.sockets" in dispatched or "linux.network.interfaces" in dispatched or "linux.network.routes" in dispatched:
            steps.append({"label": "network", "text": "Show listening ports"})
            steps.append({"label": "route", "text": "Show route table"})
        if "linux.filesystem.usage" in dispatched:
            steps.append({"label": "disk", "text": "Show disk usage"})
        if "linux.system.packages" in dispatched or "linux.packages.apt" in dispatched:
            steps.append({"label": "packages", "text": "List installed packages"})
        if any(adapter and adapter.startswith("linux.development.git") for adapter in dispatched):
            steps.append({"label": "git", "text": "Show git status"})
    if op.get("status") in {"failed", "timed_out", "cancelled", "interrupted"}:
        steps.append({"label": "diagnose", "text": "Review the failing command's output and exit status before creating any replacement plan."})
        if op.get("status") in {"failed", "timed_out"}:
            steps.append({"label": "fresh plan", "text": "Ask for a narrower, reviewed follow-up; Vortex Terminal never silently retries a failed mutation."})
    if not steps:
        steps.append({"label": "explain", "text": "Review the observed command timeline and evidence digests."})
    steps.append({"label": "plan only", "text": "Ask a new question for a narrower, reviewed follow-up."})
    return steps[:6]



def parse_expiry(raw: Any, *, default_seconds: int) -> str:
    if raw is None or raw == "":
        value = datetime.fromtimestamp(time.time() + default_seconds, tz=timezone.utc)
    elif not isinstance(raw, str):
        raise ValueError("expires_at must be an ISO-8601 string")
    else:
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("expires_at must be valid ISO-8601") from exc
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
    if value.timestamp() <= time.time():
        raise ValueError("expires_at must be in the future")
    return value.isoformat(timespec="milliseconds")


def capabilities_document() -> dict[str, Any]:
    docker = probe_executable("docker", include_version=False)
    podman = probe_executable("podman", include_version=False)
    nmap = probe_executable("nmap", include_version=False)
    try:
        agents = _load("agents.council").discover()
    except Exception:
        agents = []
    installed_agents = [item["id"] for item in agents if item.get("health", {}).get("healthy")]
    try:
        sigit_services = [{
            "id": s["id"],
            "service": s["sigit_service"],
            "title": s["title"],
            "safe_adapter": s["safe_adapter"],
            "auto_executed": False,
        } for s in _load("tools.sigit").service_listing()]
    except Exception:
        sigit_services = []
    try:
        runtime_doc = _load("runtime_capabilities").runtime_document()
    except Exception:
        runtime_doc = {"runtime": "LOCAL_LINUX"}
    return {
        "product": "Vortex Terminal",
        "version": APP_VERSION,
        **runtime_doc,
        "implemented": [
            "typed-plan-execution", "pty-sessions", "guardian", "engagements",
            "workspace-turn", "tasks", "conversations", "reports", "assessment-reports",
            "secret-slots", "sse-operations", "sse-sessions", "stop-all", "audit-chain",
            "episode-observe-act-evaluate",
            "nuclei-ffuf-nikto-amass-gobuster-adapters",
            "host-tool-discovery",
            "sigit-osint-capabilities",
            "local-ai-advisory-routing",
            "multi-provider-ai",
            "free-only-mode",
            "conversational-routing",
            "android-apk-client",
            "authorized-remote-desktop-vnc",
            "mit-license",
        ],
        "host_probes": {
            "docker": docker.get("state"),
            "podman": podman.get("state"),
            "nmap": nmap.get("state"),
            "agents_installed": installed_agents,
            "agents_catalog": [item.get("id") for item in agents],
        },
        "sigit": {
            "toolkit": "SIGIT — Simple Information Gathering Toolkit (MIT)",
            "cli": "sigit (operator-installed, interactive TUI)",
            "source": "reviewed-capability-catalog",
            "policy": "engagement-gated; never auto-run; runs only in a PTY TUI; Vortex Terminal never fabricates OSINT output.",
            "services": sigit_services,
        },
        "unavailable_unless_installed": [
            "docker-sandbox-execution",
            "ollama-inference",
            "external-agent-consult",
            "sqlmap-msfconsole-execution",
            "sigit-interactive-tui",
        ],
        "intentionally_not_implemented": [
            "fastapi-postgresql-pgvector",
            "plugin-code-execution",
            "silent-third-party-install",
            "unrestricted-llm-os-control",
            "rdp-desktop-in-app",
            "remote-desktop-without-engagement-scope",
            "remote-screen-or-keystroke-recording",
        ],
        "license": "MIT",
        "host_tool_access": {
            "setting": "host_tool_access",
            "default": False,
            "notes": "When enabled, the planner may propose typed argv for tools discovered on a safe PATH, including newly installed Kali tools. Guardian, scope, and shell=False still apply.",
        },
        "mobile": {
            "android_apk": "implemented",
            "sync_before_download": True,
            "same_api_as_workbench": True,
        },
        "remote_desktop": {
            "supported_protocols": ["vnc (RFB 3.3-3.8, noVNC client, sidecar WebSocket bridge)"],
            "not_implemented_protocols": ["rdp"],
            "shell_is_not_desktop": (
                "A local PTY session (Host Shell) and an authenticated remote shell are shell access only. "
                "Vortex never reports shell access as graphical desktop access."
            ),
            "authorization": (
                "Every session is bound to an active engagement; host, resolved addresses, and the 5900-5999 "
                "display port range are re-validated on creation, approval, and every reconnect."
            ),
            "credentials": "Typed in the operator interface, kept in memory, never persisted, logged, or exported.",
            "recording_default": "off",
            "capabilities_off_by_default": ["clipboard-sync", "file-transfer", "audio-redirection", "shared-folders"],
            "details": "/api/remote-desktop",
        },
    }


def remote_desktop_error_payload(exc: BaseException) -> tuple[int, str, str] | None:
    """Map a RemoteDesktopError to (status, code, message) without importing it eagerly."""
    try:
        module = _load("remote_desktop")
    except Exception:
        return None
    error_cls = getattr(module, "RemoteDesktopError", None)
    if error_cls is None or not isinstance(exc, error_cls):
        return None
    status = int(getattr(exc, "status", 400) or 400)
    code = str(getattr(exc, "code", "remote_desktop_error") or "remote_desktop_error")
    return status, code, redact(str(exc))[:400]


def cancel_task_operation(executor: ExecutionManager, task: dict[str, Any] | None) -> bool:
    """Cancel a live operation before a task is restarted, resumed, or deleted.

    Task lifecycle actions should never leave a running PTY/process group
    orphaned while a second task is created or the row is removed. ``cancel``
    is idempotent: an already-finished operation simply returns False.
    """
    operation_id = (task or {}).get("operation_id")
    if not operation_id:
        return False
    try:
        return bool(executor.cancel(operation_id))
    except Exception:
        return False


BROWSER_SESSION_LIMIT = 32
BROWSER_SESSION_TTL_SECONDS = 8 * 3600
MAX_STATIC_ASSET_BYTES = 8 * 1024 * 1024


def _safe_download_filename(filename: str) -> str:
    """Reduce an operator-visible filename to header-safe ASCII.

    Package filenames can originate from filesystem globs, so quotes,
    whitespace, and non-ASCII bytes are stripped (never escaped) to keep the
    Content-Disposition header injectable by nothing.
    """
    safe_name = "".join(c for c in str(filename or "") if c.isascii() and (c.isalnum() or c in "._-+"))[:128]
    return safe_name or "download.bin"


class VortexHandler(BaseHTTPRequestHandler):
    store: Store
    executor: ExecutionManager
    sessions: SessionManager
    remote: Any
    workspace: Any
    frontend: Path
    token: str | None = None
    allow_remote_host = False
    frame_hosts: list[str] = []
    server_version = f"VortexSidecar/{APP_VERSION}"
    # Browser sessions are process-local, bounded, fixed-lifetime capabilities.
    # The capability fingerprint prevents a session minted for an earlier token
    # from surviving an in-process sidecar reconfiguration.
    browser_sessions: dict[str, tuple[float, bytes]] = {}
    browser_sessions_lock = threading.Lock()
    auth_rate_limiter = AuthRateLimiter()
    _audit_fail_state: dict[str, tuple[float, int]] = {}
    _audit_fail_lock = threading.Lock()
    _class_token_lock = threading.Lock()

    def setup(self) -> None:
        super().setup()
        # Bound slow/incomplete clients. SSE emits every 200 ms, so this does
        # not shorten healthy event streams.
        self.connection.settimeout(15.0)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # BaseHTTPRequestHandler logs the full query string. Queries can contain
        # operator search text, so log only method + path and never credentials,
        # prompts, fragments, or bodies.
        path = urllib.parse.urlsplit(self.path).path
        sys.stderr.write(f'[vortex-sidecar] "{self.command} {path} {self.request_version}" {code} {size}\n')

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[vortex-sidecar] " + (fmt % args) + "\n")

    def _effective_token(self) -> str | None:
        server_token = getattr(self.server, "token", None)
        token = server_token if server_token is not None else self.token
        if not isinstance(token, str) or len(token) < MIN_SIDECAR_TOKEN_LENGTH:
            return None
        return token

    def _is_tls(self) -> bool:
        return bool(getattr(self.server, "tls_enabled", False) or isinstance(getattr(self, "connection", None), ssl.SSLSocket))

    def _session_store(self) -> tuple[dict[str, tuple[float, bytes]], threading.Lock]:
        if hasattr(self.server, "browser_sessions") and hasattr(self.server, "browser_sessions_lock"):
            return self.server.browser_sessions, self.server.browser_sessions_lock
        return type(self).browser_sessions, type(self).browser_sessions_lock

    def _rate_limiter(self) -> AuthRateLimiter:
        limiter = getattr(self.server, "auth_rate_limiter", None)
        if isinstance(limiter, AuthRateLimiter):
            return limiter
        return type(self).auth_rate_limiter

    def _token_lock(self) -> threading.Lock:
        lock = getattr(self.server, "_token_lock", None)
        if isinstance(lock, type(type(self)._class_token_lock)):
            return lock
        return type(self)._class_token_lock

    def _client_ip(self) -> str:
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        return "unknown"

    def _credential_supplied(self) -> bool:
        if self.headers.get("X-Vortex-Token"):
            return True
        raw_cookie = "; ".join(self.headers.get_all("Cookie") or [])
        return bool(re.search(r"(?:^|;)\s*Vortex-Session\s*=", raw_cookie))

    def _audit_auth_event(self, event: str, payload: dict[str, Any]) -> None:
        store = getattr(self, "store", None)
        if store is None or not hasattr(store, "append_audit"):
            return
        try:
            store.append_audit(event, payload)
        except Exception as exc:
            sys.stderr.write(f"[vortex-sidecar] audit write failed for {event}: {exc}\n")

    def _audit_auth_failure(self, client_ip: str, *, event: str, credential_supplied: bool, count: int) -> None:
        """Emit throttled auth failure audit events (never raw credentials)."""
        state = getattr(self.server, "_audit_fail_state", None)
        lock = getattr(self.server, "_audit_fail_lock", None)
        if not isinstance(state, dict):
            state = type(self)._audit_fail_state
            lock = type(self)._audit_fail_lock
        now = time.monotonic()
        should_log = True
        with lock:
            if len(state) >= 512:
                oldest = min(state, key=lambda key: state[key][0])
                state.pop(oldest, None)
            last_time, last_count = state.get(client_ip, (0.0, 0))
            if event != "auth_rate_limited" and now - last_time < 10.0 and count > 1:
                should_log = False
            else:
                state[client_ip] = (now, last_count + 1)
        if should_log:
            self._audit_auth_event(event, {
                "client_ip": client_ip,
                "method": getattr(self, "command", ""),
                "path": urllib.parse.urlsplit(getattr(self, "path", "")).path[:200],
                "credential_supplied": bool(credential_supplied),
                "failure_count": int(count),
            })

    def _require_auth(self, *, capability_only: bool = False) -> bool:
        """Enforce rate limiting + mandatory authentication; writes 401/429 on failure."""
        client_ip = self._client_ip()
        limiter = self._rate_limiter()
        allowed, retry_after = limiter.check(client_ip)
        if not allowed:
            self._json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": {"code": "rate_limited", "message": "too many failed authentication attempts; retry later"}},
                {"Retry-After": str(retry_after)},
            )
            return False
        token = self._effective_token()
        if token is None:
            self._audit_auth_event("auth_misconfigured", {"client_ip": client_ip, "reason": "missing_or_weak_token"})
            self._json(HTTPStatus.UNAUTHORIZED, {"error": {"code": "unauthorized", "message": "sidecar capability is not configured"}})
            return False
        if self._capability_authorized():
            limiter.record_success(client_ip)
            return True
        if not capability_only and self._browser_session_authorized():
            return True
        cred_supplied = self._credential_supplied()
        locked, retry_after, count = limiter.record_failure(client_ip, credential_supplied=cred_supplied)
        self._audit_auth_failure(
            client_ip,
            event="auth_rate_limited" if locked else "auth_failed",
            credential_supplied=cred_supplied,
            count=count,
        )
        if locked:
            self._json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": {"code": "rate_limited", "message": "too many failed authentication attempts; retry later"}},
                {"Retry-After": str(retry_after)},
            )
        else:
            msg = "capability header required" if capability_only else "invalid sidecar capability"
            self._json(HTTPStatus.UNAUTHORIZED, {"error": {"code": "unauthorized", "message": msg}})
        return False

    def _capability_authorized(self) -> bool:
        """Authenticate only the long-lived sidecar capability header."""
        token = self._effective_token()
        if token is None:
            return False
        supplied = self.headers.get("X-Vortex-Token", "")
        return bool(supplied and secrets.compare_digest(supplied, token))

    def _browser_session_id(self) -> str | None:
        """Return the validated browser session id, or None. Never raises."""
        token = self._effective_token()
        if token is None:
            return None
        cookie_headers = self.headers.get_all("Cookie") or []
        if len(cookie_headers) != 1:
            return None
        raw_cookie = cookie_headers[0]
        # Duplicate authentication cookies are ambiguous across user agents
        # and parsers. Fail closed rather than selecting a first/last value.
        if len(re.findall(r"(?:^|;)\s*Vortex-Session\s*=", raw_cookie)) != 1:
            return None
        try:
            cookies = SimpleCookie(raw_cookie)
            morsel = cookies.get("Vortex-Session")
            session_id = morsel.value if morsel is not None else ""
        except (TypeError, ValueError, CookieError):
            return None
        if not re.fullmatch(r"[0-9a-f]{64}", session_id):
            return None
        now = time.monotonic()
        fingerprint = hashlib.sha256(token.encode("utf-8")).digest()
        sessions, lock = self._session_store()
        with lock:
            entry = sessions.get(session_id)
            if entry is None:
                return None
            expiry, issued_for = entry
            if expiry <= now or not secrets.compare_digest(issued_for, fingerprint):
                sessions.pop(session_id, None)
                return None
            return session_id

    def _browser_session_authorized(self) -> bool:
        return self._browser_session_id() is not None

    def _auth_fingerprint(self) -> str:
        """Credential context a remote-desktop ticket is bound to.

        A ticket minted under one browser session (or under the raw capability)
        cannot be replayed by another: cross-user credentials are rejected even
        though the sidecar serves a single operator.
        """
        token = self._effective_token() or ""
        base = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if self._capability_authorized():
            return base + ":capability"
        session_id = self._browser_session_id()
        if session_id:
            return base + ":" + session_id
        return base + ":anonymous"

    def _authorized(self) -> bool:
        if self._effective_token() is None:
            return False
        if self._capability_authorized():
            return True
        return self._browser_session_authorized()

    def _session_cookie_header(self, session_id: str, *, max_age: int = BROWSER_SESSION_TTL_SECONDS) -> str:
        parts = [
            f"Vortex-Session={session_id}",
            "HttpOnly",
            "SameSite=Strict",
            "Path=/",
            f"Max-Age={int(max_age)}",
        ]
        if self._is_tls():
            parts.append("Secure")
        return "; ".join(parts)

    def _revoke_browser_session(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        sessions, lock = self._session_store()
        with lock:
            return sessions.pop(session_id, None) is not None

    def _revoke_all_browser_sessions(self) -> int:
        sessions, lock = self._session_store()
        with lock:
            count = len(sessions)
            sessions.clear()
            return count

    def _rotate_token(self, requested: str | None = None) -> tuple[str, int]:
        new_token = validate_sidecar_token(requested) if requested is not None else generate_sidecar_token()
        with self._token_lock():
            old_token = self._effective_token()
            if secrets.compare_digest(old_token or "", new_token):
                raise ValueError("new sidecar capability token must differ from the current token")
            if getattr(self.server, "token", None) is not None:
                self.server.token = new_token
            else:
                type(self).token = new_token
            revoked = self._revoke_all_browser_sessions()
            runtime_file = getattr(self.server, "runtime_file", None)
            if runtime_file is not None:
                host = str(getattr(self.server, "bind_host", "127.0.0.1"))
                port = int(getattr(self.server, "bind_port", getattr(self.server, "server_port", 0)))
                tls = self._is_tls()
                write_runtime_metadata(
                    host, port, new_token,
                    scheme="https" if tls else "http",
                    tls=tls,
                    runtime_dir=runtime_file.parent,
                )
        self._audit_auth_event("auth_token_rotated", {
            "client_ip": self._client_ip(),
            "old_fingerprint": token_fingerprint(old_token),
            "new_fingerprint": token_fingerprint(new_token),
            "sessions_revoked": revoked,
        })
        return new_token, revoked

    def _issue_browser_session(self) -> str:
        token = self._effective_token()
        if token is None:
            raise PermissionError("a configured sidecar capability is required")
        now = time.monotonic()
        fingerprint = hashlib.sha256(token.encode("utf-8")).digest()
        session_id = secrets.token_hex(32)
        sessions, lock = self._session_store()
        with lock:
            stale = [
                key for key, (expiry, issued_for) in sessions.items()
                if expiry <= now or not secrets.compare_digest(issued_for, fingerprint)
            ]
            for key in stale:
                sessions.pop(key, None)
            if len(sessions) >= BROWSER_SESSION_LIMIT:
                oldest = min(sessions, key=lambda key: sessions[key][0])
                sessions.pop(oldest, None)
            sessions[session_id] = (now + BROWSER_SESSION_TTL_SECONDS, fingerprint)
        return session_id

    @staticmethod
    def _authority(raw: str, scheme: str = "http") -> tuple[str, int] | None:
        if not raw or any(char in raw for char in "/\\\x00\r\n") or "@" in raw:
            return None
        try:
            parsed = urllib.parse.urlsplit(f"{scheme}://{raw}")
            hostname = parsed.hostname
            port = parsed.port
        except ValueError:
            return None
        if not hostname or parsed.username or parsed.password:
            return None
        hostname = hostname.rstrip(".").lower()
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            if not HOST_RE.fullmatch(hostname) or ".." in hostname:
                return None
        return hostname, port if port is not None else (443 if scheme == "https" else 80)

    def _host_allowed(self) -> bool:
        authority = self._authority((self.headers.get("Host") or "").strip())
        if authority is None:
            return False
        hostname, _port = authority
        if hostname == "localhost":
            return True
        try:
            return ipaddress.ip_address(hostname).is_loopback or self.allow_remote_host
        except ValueError:
            return self.allow_remote_host

    def _host_frame_allowed(self) -> bool:
        """True when the request Host was explicitly allow-listed for framing.

        The operator names the preview proxy host with ``--allow-frame-host``
        (exact hostname, or ``.example.com`` suffix). A cross-origin embedder
        of that origin cannot read or drive the data layer — every cross-origin
        API request is rejected by ``_browser_context_allowed`` — so a framed
        shell cannot be used to act on the operator's behalf. Default (no
        flag): nothing may embed the app.
        """
        authority = self._authority((self.headers.get("Host") or "").strip())
        if authority is None:
            return False
        hostname, _port = authority
        for allowed in type(self).frame_hosts:
            if allowed.startswith("."):
                if hostname == allowed[1:] or hostname.endswith(allowed):
                    return True
            elif hostname == allowed:
                return True
        return False

    def _browser_context_allowed(self) -> bool:
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        if origin == "null":
            return bool(self._effective_token() and self._authorized())
        try:
            parsed = urllib.parse.urlsplit(origin)
        except ValueError:
            return False
        if parsed.scheme not in {"http", "https"} or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            return False
        origin_authority = self._authority(parsed.netloc, parsed.scheme)
        host_authority = self._authority((self.headers.get("Host") or "").strip(), parsed.scheme)
        return origin_authority is not None and secrets.compare_digest(str(origin_authority), str(host_authority))

    def _guard_request(self) -> bool:
        if not self._host_allowed():
            self._json(HTTPStatus.MISDIRECTED_REQUEST, {"error": {"code": "invalid_host", "message": "request Host is not accepted by this sidecar"}})
            return False
        if not self._browser_context_allowed():
            self._json(HTTPStatus.FORBIDDEN, {"error": {"code": "cross_origin_denied", "message": "cross-origin browser requests are not accepted"}})
            return False
        return True

    def _cors_origin(self) -> str | None:
        if not self._host_allowed():
            return None
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return None
        if origin == "null":
            return "null" if self._effective_token() and self._authorized() else None
        return origin if self._browser_context_allowed() else None

    def _headers(self, content_type: str = "application/json", script_hashes: tuple[str, ...] = ()) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Authorize only the exact script bytes in the served, trusted UI file.
        # Never enable arbitrary inline scripts or relax API CSP.
        scripts = "script-src 'self'" + "".join(" 'sha256-" + value + "'" for value in script_hashes)
        if self._host_frame_allowed():
            # The operator allow-listed this preview proxy host for framing.
            # CSP frame-ancestors (not X-Frame-Options) names the exact origin.
            authority = self._authority((self.headers.get("Host") or "").strip())
            hostname = authority[0] if authority else ""
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; " + scripts + "; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self' https://" + hostname + "; form-action 'self'")
        else:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; " + scripts + "; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=()")
        origin = self._cors_origin()
        if origin is not None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Vortex-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")

    def _write(self, raw: bytes) -> None:
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The client closed its request early (e.g. browser timeout while
            # aggregate probes ran). The handler must exit quietly instead of
            # surfacing a crash trace as a failed sidecar response.
            return
        except OSError as exc:
            import errno as _errno
            if exc.errno in (_errno.EPIPE, _errno.ECONNRESET, _errno.ECONNABORTED):
                return
            raise

    def _json(self, code: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
        raw = (canonical({"schema_version": SCHEMA_VERSION, **payload}) + "\n").encode()
        self.send_response(code)
        self._headers()
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self._write(raw)

    def _read_json(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("transfer-encoded request bodies are not accepted")
        if self.headers.get_content_type().lower() != "application/json":
            raise UnsupportedMediaType("Content-Type must be application/json")
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid content length") from exc
        if length < 0 or length > 256 * 1024:
            raise ValueError("request too large")
        payload = json.loads(self.rfile.read(length) or b"{}")
        if payload is None:
            return {}
        if not isinstance(payload, dict):
            raise ValueError("JSON object required")
        return payload

    @staticmethod
    def _flag(body: dict[str, Any], key: str) -> bool:
        return body.get(key) is True

    @staticmethod
    def _text(body: dict[str, Any], key: str) -> str | None:
        value = body.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        return value

    @staticmethod
    def _optional_str(body: dict[str, Any], key: str) -> str | None:
        value = body.get(key)
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        return value

    def _dependency_plan(self, body: dict[str, Any], *, item_id: str | None = None, custom_package: str | None = None) -> dict[str, Any]:
        """Build, but never execute, one reviewed dependency proposal."""
        if bool(item_id) == bool(custom_package):
            raise ValueError("provide exactly one dependency id or custom package name")
        deps = _load("dependencies")
        proposal = deps.custom_package_proposal(custom_package) if custom_package else deps.proposal_for(item_id or "")
        if proposal.get("installed") or proposal.get("method") != "apt" or not proposal.get("plan_request"):
            return {"install": proposal, "planned": False, "auto_install": False}
        result = _load("orchestrate").run_turn(
            self.store, self.workspace, self.executor, proposal["plan_request"],
            cwd=self._optional_str(body, "cwd"), engagement_id=None,
            conversation_id=self._optional_str(body, "conversation_id"),
            settings=_load("config").load_settings(),
        )
        return {"install": proposal, "planned": True, "auto_install": False, **result}

    def _configured_sidecar_origin(self) -> tuple[str, str, int]:
        scheme = "https" if self._is_tls() else "http"
        raw_host = str(getattr(self.server, "bind_host", "127.0.0.1") or "127.0.0.1").strip()
        if raw_host in ("0.0.0.0", ""):
            host = "127.0.0.1"
        elif raw_host == "::":
            host = "::1"
        else:
            host = raw_host
        port = int(getattr(self.server, "bind_port", getattr(self.server, "server_port", 8765)) or 8765)
        return scheme, host, port

    def _sidecar_url_from_request(self, body: dict[str, Any]) -> str:
        scheme, bind_host, bind_port = self._configured_sidecar_origin()
        explicit = self._optional_str(body, "sidecar_url")
        if explicit:
            url = explicit.strip()
            if any(c in url for c in "\x00\n\r"):
                raise ValueError("sidecar_url contains control characters")
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
                raise ValueError("sidecar_url must be an http(s) URL without credentials")
            target_host = parsed.hostname.strip().lower()
            allowed_host = bind_host.strip("[]").lower()
            if not _loopback_bind(target_host) and target_host != allowed_host:
                raise ValueError("sidecar_url must target loopback or the configured sidecar bind host")
            return url if url.endswith("/") else url + "/"
        formatted_host = f"[{bind_host}]" if ":" in bind_host and not bind_host.startswith("[") else bind_host
        return f"{scheme}://{formatted_host}:{bind_port}/"

    @staticmethod
    def _report_format(query: dict[str, list[str]], default: str = "json") -> str:
        fmt = (query.get("format") or [default])[0]
        if not isinstance(fmt, str) or fmt.lower() not in {"md", "html", "json", "pdf"}:
            raise ValueError("report format must be md, html, json, or pdf")
        return fmt.lower()

    @staticmethod
    def _query_text(query: dict[str, list[str]], key: str, default: str = "", limit: int = 200) -> str:
        value = (query.get(key) or [default])[0]
        if value is None:
            return default
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        if len(value) > limit:
            raise ValueError(f"{key} is too long")
        return value

    @staticmethod
    def _bounded_int(body: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
        value = body.get(key, default)
        if value is None:
            value = default
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError(f"{key} must be an integer")
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer") from exc
        return max(lo, min(number, hi))

    def do_OPTIONS(self) -> None:
        if not self._guard_request():
            return
        if not self._require_auth():
            return
        self.send_response(HTTPStatus.NO_CONTENT); self._headers(); self.send_header("Content-Length", "0"); self.end_headers()

    def _ui_index(self) -> Path:
        """Resolve the UI shell: built React app when present, else legacy vanilla UI.

        The React shell (`dist/index.html`, single-file Vite build) is served
        automatically once `npm run build` has produced it; `VORTEX_UI=legacy`
        forces the legacy `frontend/index.html`. Missing build output falls
        back honestly instead of 404ing the whole app.
        """
        try:
            if os.environ.get("VORTEX_UI", "").strip().lower() != "legacy":
                candidate = self.frontend.parent / "dist" / "index.html"
                if candidate.is_file():
                    return candidate
        except (OSError, ValueError):
            pass
        return self.frontend / "index.html"

    def _asset_candidate(self) -> tuple[Path | None, str]:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        relative = Path(path.removeprefix("/assets/")).as_posix() if path.startswith("/assets/") else None
        if relative is None:
            return None, "application/octet-stream"
        asset = (self.frontend / relative).resolve()
        if not asset.is_file():
            asset = (self.frontend.parent / "assets" / relative).resolve()
        allowed = (self.frontend.resolve(), (self.frontend.parent / "assets").resolve())
        def is_under(candidate: Path, root: Path) -> bool:
            try:
                return os.path.commonpath((str(candidate), str(root))) == str(root)
            except ValueError:
                return False
        mime = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}.get(asset.suffix, "application/octet-stream")
        if any(is_under(asset, root) for root in allowed) and asset.is_file():
            return asset, mime
        return None, mime

    def do_HEAD(self) -> None:
        if not self._guard_request():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        public_asset = path in {"/", "/index.html"} or path.startswith("/assets/")
        if not public_asset and not self._require_auth():
            return
        if path == "/" or path == "/index.html":
            asset = self._ui_index()
        else:
            asset, mime = self._asset_candidate()
            if asset is None:
                self.send_response(HTTPStatus.NOT_IMPLEMENTED)
                self._headers("text/plain")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        try:
            details = asset.stat()
            if not stat.S_ISREG(details.st_mode) or not 0 <= details.st_size <= MAX_STATIC_ASSET_BYTES:
                raise OSError("static asset is not a bounded regular file")
            self.send_response(200)
            self._headers("text/html; charset=utf-8" if path in ("/", "/index.html") else mime, self._inline_script_hashes(asset.read_bytes()) if path in ("/", "/index.html") else ())
            self.send_header("Content-Length", str(details.st_size))
            self.end_headers()
        except (OSError, ValueError):
            self.send_response(404)
            self._headers("text/plain")
            self.send_header("Content-Length", "0")
            self.end_headers()

    def _client_left(self, seconds: float) -> bool:
        """Wait between stream events, but stop as soon as the client disconnects.

        An event-stream client sends nothing more, so readable means closed.
        """
        watch = select.poll()
        watch.register(self.connection, select.POLLIN | select.POLLHUP | select.POLLERR)
        return bool(watch.poll(int(seconds * 1000)))

    def _local_ai_options(self, body: dict[str, Any], settings: dict[str, Any]) -> None:
        """Per-task mode override and a client-chosen run id for live progress."""
        mode, run_id = self._optional_str(body, "ai_mode"), self._optional_str(body, "ai_run_id")
        if mode is not None:
            if mode not in _load("models.orchestrator").MODES:
                raise ValueError("ai_mode must be auto, fast, specialist, or council")
            settings["local_ai_task_mode"] = mode
        if run_id is not None:
            if not re.fullmatch(r"[0-9a-f]{32}", run_id) or _load("models.orchestrator").get_run(self.store, run_id):
                raise ValueError("ai_run_id must be a new 32-character hexadecimal id")
            settings["local_ai_run_id"] = run_id

    def _local_ai_post(self, path: str, body: dict[str, Any]) -> None:
        """Operator actions on the local orchestrator. None of them executes a command."""
        orchestrator, registry = _load("models.orchestrator"), _load("models.local_registry")
        settings = _load("config").load_settings()
        name = self._text(body, "name")
        action = path[len("/api/local-ai/"):]
        try:
            if action in {"runs", "explain"}:
                request = self._text(body, "request")
                if not request or len(request) > 20000:
                    raise ValueError("request must be 1 to 20000 characters")
                task, items = orchestrator.split_request(request)
                options = {"mode": self._optional_str(body, "ai_mode"), "conversation_id": self._optional_str(body, "conversation_id"), "evidence": items}
                if action == "explain":
                    return self._json(200, {"decision": orchestrator.explain(self.store, settings, task, **options)})
                try:
                    return self._json(202, {"run": orchestrator.start(self.store, settings, task, **options)})
                except orchestrator.TooManyRunsError as exc:
                    return self._json(429, {"error": {"code": "too_many_runs", "message": redact(str(exc))}})
            if action == "cancel":
                return self._json(202, {"cancelled": orchestrator.cancel_run(self._optional_str(body, "run_id"))})
            if action == "session-mode":
                conversation = self._text(body, "conversation_id")
                if not conversation or not self.workspace.get_conversation(conversation):
                    raise ValueError("a known conversation_id is required")
                registry.set_session_mode(self.store, conversation, self._optional_str(body, "mode"))
                return self._json(200, {"session_mode": registry.session_mode(self.store, conversation)})
            if action == "benchmark/cancel":
                return self._json(202, {"cancelled": _load("models.local_benchmark").cancel_job()})
            if not name:
                raise ValueError("model name is required")
            name = registry.require(name)
            if action == "pull":
                if any(item["name"] == name and item["available"] for item in registry.snapshot(self.store, settings)["models"]):
                    raise ValueError("This model is already installed and verified; nothing was downloaded.")
                return self._json(202, {"download": _load("models.manager").pull_model(name, queue=True)})
            if action == "load":
                return self._json(200, {"model": _load("models.local_runtime").load(self.store, settings, name)})
            if action == "unload":
                return self._json(200, {"model": _load("models.local_runtime").unload(settings, name)})
            if action == "benchmark":
                capabilities = body.get("capabilities")
                if capabilities is not None and (not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities)):
                    raise ValueError("capabilities must be a list of names")
                return self._json(202, {"benchmark": _load("models.local_benchmark").start_job(self.store, settings, name, capabilities)})
            if action in {"approve", "enable"}:
                value = body.get("value")
                if not isinstance(value, bool):
                    raise ValueError("value must be true or false")
                if action == "approve":
                    registry.approve(self.store, settings, name, value)
                else:
                    registry.set_enabled(self.store, name, value)
                self.store.append_audit(f"local_model_{action}", {"model": name, "value": value})
                return self._json(200, {"model": next(item for item in registry.snapshot(self.store, settings)["models"] if item["name"] == name)})
        except Exception as exc:
            if hasattr(exc, "kind") and hasattr(exc, "detail"):  # OllamaError
                return self._json(409, {"error": {"code": f"ollama_{exc.kind}", "message": redact(exc.detail)}})
            raise
        return self._json(404, {"error": {"code": "not_found", "message": "unknown local AI action"}})

    def do_GET(self) -> None:
        if not self._guard_request(): return
        parsed = urllib.parse.urlparse(self.path); path = parsed.path
        public_asset = path in {"/", "/index.html"} or path.startswith("/assets/")
        if not public_asset and not self._require_auth():
            return
        try:
            if path == "/api/auth/status":
                sessions, lock = self._session_store()
                now = time.monotonic()
                with lock:
                    active_sessions = sum(1 for expiry, _fp in sessions.values() if expiry > now)
                return self._json(200, {
                    "authenticated": True,
                    "auth_method": "capability" if self._capability_authorized() else "session",
                    "tls": self._is_tls(),
                    "token_fingerprint": token_fingerprint(self._effective_token()),
                    "active_sessions": active_sessions,
                })
            if path == "/api/bootstrap":
                collect_bootstrap = _load("bootstrap").collect
                return self._json(200, {"bootstrap": collect_bootstrap()})
            if path == "/api/health":
                try:
                    load_settings = _load("config").load_settings
                    collect = _load("health").collect
                    rt = _load("runtime_capabilities")
                    payload = collect(self.store, self.sessions, load_settings())
                    return self._json(200, {"ok": True, "version": APP_VERSION, "backend": "online", "runtime": rt.RUNTIME_LOCAL, "runtime_label": rt.runtime_label(rt.RUNTIME_LOCAL), "health": payload, "offline": payload.get("offline"), "interrupted_tasks": self.workspace.interrupted_tasks()})
                except Exception as exc:
                    return self._json(200, {"ok": False, "version": APP_VERSION, "backend": "online", "runtime": "LOCAL_LINUX", "health_error": redact(str(exc))})
            if path == "/api/system/health":
                load_settings = _load("config").load_settings
                collect = _load("health").collect
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_probe_lookups()
                return self._json(200, {"health": collect(self.store, self.sessions, load_settings())})
            if path == "/api/capabilities":
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    clear_probe_caches()
                payload = _CAPABILITIES_CACHE.get("document", capabilities_document)
                return self._json(200, payload)
            if path == "/api/agents":
                from agents.council import discover
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_probe_lookups()
                return self._json(200, {"agents": discover()})
            if path == "/api/models":
                load_settings = _load("config").load_settings
                from models.router import model_status
                return self._json(200, {"model": model_status(load_settings())})
            if path == "/api/providers":
                load_settings = _load("config").load_settings
                providers_manager = _load("providers.manager").manager()
                query = urllib.parse.parse_qs(parsed.query)
                probe = _query_flag(query, "fresh")
                return self._json(200, {"providers": providers_manager.providers_snapshot(load_settings(), probe_local=probe)})
            if path == "/api/providers/diagnostics":
                load_settings = _load("config").load_settings
                providers_manager = _load("providers.manager").manager()
                return self._json(200, {"diagnostics": providers_manager.diagnostics(load_settings())})
            if path == "/api/local-ai":
                settings = _load("config").load_settings()
                payload = _load("models.orchestrator").status(self.store, settings)
                payload["benchmark"] = _load("models.local_benchmark").job()
                conversation = (urllib.parse.parse_qs(parsed.query).get("conversation_id") or [""])[0][:80]
                payload["session_mode"] = _load("models.local_registry").session_mode(self.store, conversation)
                return self._json(200, {"local_ai": payload})
            if path == "/api/local-ai/environment":
                return self._json(200, {"environment": _load("models.local_registry").environment()})
            if path == "/api/local-ai/runs":
                return self._json(200, {"runs": _load("models.orchestrator").list_runs(self.store)})
            if path.startswith("/api/local-ai/runs/"):
                found = _load("models.orchestrator").get_run(self.store, path.rsplit("/", 1)[-1])
                if not found:
                    return self._json(404, {"error": {"code": "not_found", "message": "local AI run not found"}})
                return self._json(200, {"run": found})
            if path == "/api/ollama":
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_gguf_scan()
                    _invalidate_probe_lookups()
                manager = _load("models.manager")
                settings = _load("config").load_settings()
                runtime = manager.runtime_status()
                payload = {"ollama": runtime, "models": manager.catalog(runtime, settings)}
                try:
                    from models.router import live_routing
                    payload["routing"] = live_routing(settings)
                except Exception as exc:  # routing is advisory-only; never break status
                    payload["routing"] = {"winner": "deterministic", "reason": f"routing snapshot failed: {redact(str(exc))[:160]}", "ranking": []}
                return self._json(200, payload)
            if path == "/api/models/gguf":
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_gguf_scan()
                gguf = _load("models.gguf")
                settings = _load("config").load_settings()
                return self._json(200, {"gguf": gguf.status(settings)})
            if path == "/api/llamafile":
                llamafile = _load("models.llamafile")
                settings = _load("config").load_settings()
                return self._json(200, {"llamafile": llamafile.status(settings)})
            if path == "/api/agents/upstream":
                upstream = _load("agents.upstream")
                return self._json(200, {"upstream": upstream.table()})
            if path == "/api/assist/coverage":
                assist_module = _load("models.assist")
                return self._json(200, {"coverage": assist_module.coverage()})
            if path == "/api/settings":
                load_settings = _load("config").load_settings
                return self._json(200, {"settings": load_settings()})
            if path == "/api/setup":
                load_settings = _load("config").load_settings
                setup_checks = _load("health").setup_checks
                return self._json(200, {"setup": setup_checks(self.store, load_settings())})
            if path == "/api/dependencies":
                deps = _load("dependencies")
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_probe_lookups()
                    _DEPENDENCIES_CACHE.invalidate("inventory")
                    _TOOLS_CACHE.invalidate("catalog")
                    _TOOLS_REGISTRY_CACHE.invalidate("inventory")
                return self._json(200, {"dependencies": _DEPENDENCIES_CACHE.get("inventory", deps.inventory)})
            if path == "/api/dependencies/proposal":
                deps = _load("dependencies")
                query = urllib.parse.parse_qs(parsed.query)
                item_id = self._query_text(query, "id", "")
                settings = _load("config").load_settings()
                return self._json(200, {"install": deps.proposal_for(item_id, settings)})
            if path == "/api/install/commands":
                settings = _load("config").load_settings()
                return self._json(200, _load("install_commands").assemble(settings))
            if path == "/api/secrets":
                secret_status = _load("secretstore").status
                return self._json(200, {"secrets": secret_status()})
            if path == "/api/aiops/stream":
                self.send_response(200)
                self._headers("text/event-stream")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                manager = _load("models.manager")
                for _ in range(36):
                    settings = _load("config").load_settings()
                    try:
                        runtime = manager.runtime_status()
                        payload = {"schema_version": SCHEMA_VERSION, "routing": None, "models": manager.catalog(runtime, settings)}
                        try:
                            from models.router import live_routing
                            payload["routing"] = live_routing(settings)
                        except Exception as exc:
                            payload["routing"] = {"winner": "deterministic", "reason": f"routing snapshot failed: {redact(str(exc))[:160]}", "ranking": []}
                    except Exception as exc:
                        payload = {"schema_version": SCHEMA_VERSION, "routing": {"winner": "deterministic", "reason": f"aiops snapshot failed: {redact(str(exc))[:160]}", "ranking": []}, "models": {}}
                    try:
                        self._write(f"event: routing\ndata: {json.dumps(payload)}\n\n".encode())
                        self.wfile.flush()
                    except OSError:
                        break
                    if self._client_left(10.0):
                        break
                return
            if path.startswith("/api/operations/") and path.endswith("/stream"):
                op_id = path.split("/")[-2]
                self.send_response(200)
                self._headers("text/event-stream")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                for _ in range(300):
                    op = self.store.get_operation(op_id)
                    payload = json.dumps({"schema_version": SCHEMA_VERSION, "operation": op})
                    try:
                        self._write(f"data: {payload}\n\n".encode())
                        self.wfile.flush()
                    except OSError:
                        break
                    if not op or op.get("status") not in ("started", "running"):
                        break
                    time.sleep(0.2)
                return
            if path == "/api/findings":
                return self._json(200, {"findings": self.workspace.list_findings()})
            if path == "/api/assets/graph":
                query = urllib.parse.parse_qs(parsed.query)
                limit = self._query_text(query, "limit", "200", limit=5)
                try:
                    limit_i = int(limit)
                except (TypeError, ValueError):
                    limit_i = 200
                settings = _load("config").load_settings()
                return self._json(200, {"graph": self.workspace.asset_graph(max(1, min(limit_i, 500)), settings)})
            if path == "/api/arbitration/history":
                query = urllib.parse.parse_qs(parsed.query)
                limit = self._bounded_int({"limit": self._query_text(query, "limit", "50")}, "limit", 50, 1, 200)
                if hasattr(self.workspace, "list_arbitrations"):
                    return self._json(200, {"arbitrations": self.workspace.list_arbitrations(limit)})
                return self._json(200, {"arbitrations": []})
            if path.startswith("/api/arbitration/lineage/"):
                msg_id = path.rsplit("/", 1)[-1]
                if hasattr(self.workspace, "get_arbitration_by_message"):
                    arb = self.workspace.get_arbitration_by_message(msg_id)
                    if arb:
                        return self._json(200, {"arbitration": arb})
                return self._json(404, {"error": {"code": "not_found", "message": "arbitration record not found"}})
            if path == "/api/search":
                query = urllib.parse.parse_qs(parsed.query)
                settings = _load("config").load_settings()
                return self._json(200, {"search": self.workspace.search_all(self._query_text(query, "q", "", limit=200), settings=settings)})
            if path == "/api/dashboard":
                load_settings = _load("config").load_settings
                collect = _load("dashboard").collect
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_probe_lookups()
                return self._json(200, {"dashboard": collect(self.store, self.workspace, load_settings())})
            if path == "/api/tools/route":
                from tools.router import route
                query = urllib.parse.parse_qs(parsed.query)
                return self._json(200, {"route": route(self._query_text(query, "q", ""))})
            if path == "/api/reports/system":
                render_system = _load("reports.engine").render_system
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_probe_lookups()
                    _TOOLS_REGISTRY_CACHE.invalidate("inventory")
                    _DOCTOR_CACHE.invalidate("context")
                tools = _TOOLS_REGISTRY_CACHE.get("inventory", lambda: _load("tools.registry").inventory())
                fmt = self._report_format(query, "json")
                data, content_type, ext = render_system(fmt, _DOCTOR_CACHE.get("context", detect_context), tools)
                self.send_response(200)
                self._headers(content_type)
                self.send_header("Content-Disposition", f'attachment; filename="vortex-system.{ext}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self._write(data)
                return
            if path == "/api/conversations":
                query = urllib.parse.parse_qs(parsed.query)
                needle = self._query_text(query, "q", "")
                return self._json(200, {"conversations": self.workspace.list_conversations(needle or None)})
            if path.startswith("/api/conversations/") and path.endswith("/export"):
                cid = path.split("/")[-2]
                payload = {"schema_version": SCHEMA_VERSION, "export": self.workspace.export_conversation(cid)}
                raw = (canonical(payload) + "\n").encode()
                self.send_response(200)
                self._headers("application/json")
                self.send_header("Content-Disposition", f'attachment; filename="conversation-{cid[:12]}.json"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self._write(raw)
                return
            if path.startswith("/api/conversations/"):
                cid = path.rsplit("/", 1)[-1]
                item = self.workspace.get_conversation(cid)
                if not item:
                    return self._json(404, {"error": {"code": "not_found", "message": "conversation not found"}})
                return self._json(200, {"conversation": item, "messages": self.workspace.list_messages(cid)})
            if path == "/api/tasks":
                return self._json(200, {"tasks": self.workspace.list_tasks(), "interrupted": self.workspace.interrupted_tasks()})
            if path.startswith("/api/tasks/") and path.endswith("/events"):
                task_id = path.split("/")[-2]
                item = self.workspace.get_task(task_id)
                if not item:
                    return self._json(404, {"error": {"code": "not_found", "message": "task not found"}})
                return self._json(200, {"task": item, "events": self.workspace.list_task_events(task_id)})
            if path.startswith("/api/tasks/") and path.endswith("/episode"):
                task_id = path.split("/")[-2]
                item = self.workspace.get_task(task_id)
                if not item:
                    return self._json(404, {"error": {"code": "not_found", "message": "task not found"}})
                return self._json(200, {
                    "task": item,
                    "observation": (item.get("result") or {}).get("observation"),
                    "episode": (item.get("result") or {}).get("episode"),
                    "events": [row for row in self.workspace.list_task_events(task_id) if row.get("kind") == "episode_step"],
                })
            if path.startswith("/api/tasks/") and path.count("/") == 3:
                item = self.workspace.get_task(path.rsplit("/", 1)[-1])
                return self._json(200 if item else 404, {"task": item} if item else {"error": {"code": "not_found", "message": "task not found"}})
            if path == "/api/agent/runs":
                agent = _load("agent_mode")
                return self._json(200, {"runs": agent.list_runs(self.store)})
            if path.startswith("/api/agent/runs/") and path.endswith("/stream"):
                agent = _load("agent_mode")
                run_id = path.split("/")[-2]
                if not agent.RUN_ID_RE.match(run_id or ""):
                    return self._json(404, {"error": {"code": "not_found", "message": "agent run not found"}})
                query = urllib.parse.parse_qs(parsed.query)
                try:
                    since = int(self._query_text(query, "since", "0", limit=16))
                except (TypeError, ValueError) as exc:
                    raise PolicyError("since must be an integer") from exc
                if since < 0:
                    raise PolicyError("since must be >= 0")
                if not agent.get_run(self.store, run_id):
                    return self._json(404, {"error": {"code": "not_found", "message": "agent run not found"}})
                self.send_response(200)
                self._headers("text/event-stream")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                for _ in range(300):
                    payload = agent.events_since(self.store, run_id, since)
                    try:
                        self._write(f"data: {json.dumps({'schema_version': SCHEMA_VERSION, **payload})}\n\n".encode())
                        self.wfile.flush()
                    except OSError:
                        break
                    events = payload.get("events") or []
                    if events:
                        since = events[-1]["seq"]
                    status = (payload.get("run") or {}).get("status")
                    if not payload.get("run") or status == "finished":
                        break
                    time.sleep(0.4)
                return
            if path.startswith("/api/agent/runs/") and path.count("/") == 4:
                agent = _load("agent_mode")
                run_id = path.rsplit("/", 1)[-1]
                if not agent.RUN_ID_RE.match(run_id or ""):
                    return self._json(404, {"error": {"code": "not_found", "message": "agent run not found"}})
                payload = agent.events_since(self.store, run_id, 0)
                if not payload.get("run"):
                    return self._json(404, {"error": {"code": "not_found", "message": "agent run not found"}})
                return self._json(200, payload)
            if path == "/api/memory":
                return self._json(200, {"memories": self.workspace.list_memories()})
            if path == "/api/learning":
                return self._json(200, {"experiences": self.workspace.list_experiences(), "procedures": self.workspace.list_procedures()})
            if path == "/api/reports":
                return self._json(200, {"reports": self.workspace.list_reports()})
            if path.startswith("/api/reports/") and path.endswith("/download"):
                report_id = path.split("/")[-2]
                query = urllib.parse.parse_qs(parsed.query)
                fmt = self._report_format(query, "md")
                report = self.workspace.get_report(report_id)
                if not report:
                    return self._json(404, {"error": {"code": "not_found", "message": "report not found"}})
                operation = self.store.get_operation(report.get("operation_id") or "") or {"status": report.get("body", {}).get("status"), "commands": [], "id": report.get("operation_id"), "plan_id": "", "analysis": {"fact": report.get("body", {}).get("markdown", "")}}
                plan = self.store.get_plan(operation.get("plan_id") or "") if operation.get("plan_id") else {}
                task = self.workspace.get_task(report.get("task_id") or "") if report.get("task_id") else None
                render = _load("reports.engine").render
                data, content_type, ext = render(fmt, operation, plan or {}, task)
                self.send_response(200)
                self._headers(content_type)
                self.send_header("Content-Disposition", f'attachment; filename="{report_id}.{ext}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self._write(data)
                return
            if path.startswith("/api/reports/") and len(path.split("/")) == 4:
                # JSON single-report read for inline preview. Downloads stay on
                # the /download branch (which also serves the desktop shell).
                report_id = path.split("/")[-1]
                report = self.workspace.get_report(report_id)
                if not report:
                    return self._json(404, {"error": {"code": "not_found", "message": "report not found"}})
                operation = self.store.get_operation(report.get("operation_id") or "") or {"status": report.get("body", {}).get("status"), "commands": [], "id": report.get("operation_id"), "plan_id": "", "analysis": {"fact": report.get("body", {}).get("markdown", "")}}
                plan = self.store.get_plan(operation.get("plan_id") or "") if operation.get("plan_id") else {}
                task = self.workspace.get_task(report.get("task_id") or "") if report.get("task_id") else None
                data, _content_type, _ext = _load("reports.engine").render("md", operation, plan or {}, task)
                return self._json(200, {"report": report, "markdown": data.decode("utf-8", "replace")})
            if path == "/api/doctor":
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_probe_lookups()
                    _DOCTOR_CACHE.invalidate("context")
                return self._json(200, {"doctor": _DOCTOR_CACHE.get("context", detect_context)})
            if path == "/api/tools/host":
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_probe_lookups()
                    _HOST_TOOLS_CACHE.invalidate("scan")
                    try:
                        _load("tools.hostscan").invalidate_host_scan_cache()
                    except Exception:
                        pass
                def _host_scan() -> dict[str, Any]:
                    return _load("tools.hostscan").scan_host_tools(persist=False, use_cache=True)
                scan = _HOST_TOOLS_CACHE.get("scan", _host_scan)
                try:
                    access = _load("config").load_settings().get("host_tool_access") is True
                except Exception:
                    access = False
                return self._json(200, {"host_tools": scan, "host_tool_access": access})
            if path == "/api/mobile/apk":
                try:
                    status = _load("mobile.apkbuild").apk_status()
                except Exception as exc:
                    status = {"ok": False, "built": False, "message": redact(str(exc))}
                return self._json(200, {"apk": status, "license": "MIT"})
            if path == "/api/mobile/apk/download":
                try:
                    builder = _load("mobile.apkbuild")
                    status = builder.apk_status()
                    apk_path = Path(status["path"]) if status.get("built") else None
                    if not apk_path:
                        return self._json(404, {"error": {"code": "not_found", "message": "APK has not been synced yet. POST /api/mobile/apk first."}})
                    return self._download_owner_file(
                        apk_path, "application/vnd.android.package-archive", "vortex.apk",
                        max_bytes=builder._MAX_APK_BYTES,
                        expected_size=int(status["size_bytes"]),
                        expected_sha256=str(status["sha256"]),
                    )
                except Exception as exc:
                    return self._json(500, {"error": {"code": "internal_error", "message": redact(str(exc))}})
            if path == "/api/desktop/deb":
                try:
                    status = _load("debbuild").deb_status()
                except Exception as exc:
                    status = {"ok": False, "built": False, "message": redact(str(exc))}
                return self._json(200, {"deb": status, "license": "MIT"})
            if path == "/api/desktop/deb/download":
                try:
                    builder = _load("debbuild")
                    status = builder.deb_status()
                    deb_path = Path(status["path"]) if status.get("built") else None
                    if not deb_path:
                        return self._json(404, {"error": {"code": "not_found", "message": "Desktop package has not been built yet. POST /api/desktop/deb first."}})
                    return self._download_owner_file(
                        deb_path, "application/vnd.debian.binary-package", str(status["filename"]),
                        max_bytes=builder._MAX_PACKAGE_BYTES,
                        expected_size=int(status["size_bytes"]),
                        expected_sha256=str(status["sha256"]),
                    )
                except Exception as exc:
                    return self._json(500, {"error": {"code": "internal_error", "message": redact(str(exc))}})
            if path == "/api/license":
                license_path = Path(__file__).resolve().parent.parent / "LICENSE"
                notice_path = Path(__file__).resolve().parent.parent / "NOTICE"
                text = license_path.read_text(encoding="utf-8") if license_path.is_file() else "MIT License"
                notice = notice_path.read_text(encoding="utf-8") if notice_path.is_file() else ""
                return self._json(200, {"spdx": "MIT", "name": "MIT License", "license": text, "notice": notice})
            if path == "/api/tools":
                query = urllib.parse.parse_qs(parsed.query)
                if _query_flag(query, "fresh"):
                    _invalidate_probe_lookups()
                    _TOOLS_CACHE.invalidate("catalog")
                def _tools_inventory() -> list[dict[str, Any]]:
                    return [
                        probe_executable(name, include_version=False) | {"family": meta["family"], "role": meta["role"]}
                        for name, meta in TOOL_CATALOG.items()
                    ]
                return self._json(200, {"tools": _TOOLS_CACHE.get("catalog", _tools_inventory)})
            if path == "/api/remote-desktop":
                return self._json(200, {"remote_desktop": self.remote.capabilities(), "sessions": self.remote.list()})
            if path == "/api/remote-desktop/sessions":
                return self._json(200, {
                    "sessions": self.remote.list(),
                    "limits": self.remote.capabilities().get("limits"),
                    "allow_unencrypted": self.remote.allow_unencrypted(),
                })
            if path.startswith("/api/remote-desktop/sessions/"):
                parts = path.split("/")
                if len(parts) == 6 and parts[-1] == "stream":
                    return self._remote_desktop_stream(parts[-2])
                if len(parts) == 5:
                    session = self.remote.info(parts[-1])
                    return self._json(200 if session else 404, {"session": session} if session else {"error": {"code": "not_found", "message": "remote-desktop session not found"}})
            if path == "/api/sessions": return self._json(200, {"sessions": self.sessions.list()})
            if path.startswith("/api/sessions/"):
                parts = path.split("/")
                if len(parts) == 5 and parts[-1] == "stream":
                    session_id = parts[-2]
                    query = urllib.parse.parse_qs(parsed.query)
                    try:
                        since = int(self._query_text(query, "since", "0", limit=16))
                    except (TypeError, ValueError) as exc:
                        raise PolicyError("since must be an integer") from exc
                    if since < 0:
                        raise PolicyError("since must be >= 0")
                    self.send_response(200)
                    self._headers("text/event-stream")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    for _ in range(300):
                        payload = self.sessions.events_since(session_id, since)
                        try:
                            self._write(f"data: {json.dumps({'schema_version': SCHEMA_VERSION, **payload})}\n\n".encode())
                            self.wfile.flush()
                        except OSError:
                            break
                        events = payload.get("events") or []
                        if events:
                            since = events[-1]["seq"]
                        status = (payload.get("session") or {}).get("status")
                        if not payload.get("session") or status not in ("starting", "running"):
                            break
                        time.sleep(0.2)
                    return
                if len(parts) == 5 and parts[-1] == "events":
                    query = urllib.parse.parse_qs(parsed.query)
                    return self._json(200, self.sessions.events_since(parts[-2], self._query_text(query, "since", "0", limit=16)))
                if len(parts) == 4:
                    session = self.sessions.info(parts[-1])
                    return self._json(200 if session else 404, {"session": session} if session else {"error": {"code": "not_found", "message": "session not found"}})
            if path == "/api/artifacts": return self._json(200, {"artifacts": self.store.list_artifacts()})
            if path == "/api/history": return self._json(200, {"history": self.store.list_history()})
            if path == "/api/engagements":
                items = [self.workspace.enrich_engagement(item) for item in self.store.list_engagements()]
                return self._json(200, {"engagements": items})
            if path.startswith("/api/agents/") and path.endswith("/install"):
                from agents.install import proposal
                return self._json(200, {"install": proposal(path.split("/")[-2])})
            if path.startswith("/api/reports/assessment/"):
                from reports.assessment import as_operation_view, build
                from reports.engine import render
                eng_id = path.rsplit("/", 1)[-1]
                engagement = self.workspace.enrich_engagement(self.store.get_engagement(eng_id))
                if not engagement:
                    return self._json(404, {"error": {"code": "not_found", "message": "engagement not found"}})
                findings = [item for item in self.workspace.list_findings() if item.get("engagement_id") == eng_id]
                operations = self.workspace.operations_for_engagement(eng_id)
                document = build(engagement, findings, operations)
                query = urllib.parse.parse_qs(parsed.query)
                fmt = self._report_format(query, "json")
                if fmt == "json":
                    return self._json(200, {"report": document})
                data, content_type, ext = render(fmt, as_operation_view(document), {"request": "assessment"}, {"id": eng_id})
                self.send_response(200)
                self._headers(content_type)
                self.send_header("Content-Disposition", f'attachment; filename="assessment-{eng_id[:8]}.{ext}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self._write(data)
                return
            if path == "/api/audit/verify": return self._json(200, {"audit": self.store.verify_audit()})
            if path == "/api/intelligence/profiles":
                try:
                    try:
                        from .intelligence.profiles import profile_catalog
                    except ImportError:
                        from intelligence.profiles import profile_catalog  # type: ignore
                    return self._json(200, {"profiles": profile_catalog()})
                except Exception as exc:
                    return self._json(500, {"error": {"code": "intelligence_error", "message": str(exc)[:200]}})
            if path == "/api/intelligence/models":
                try:
                    try:
                        from .intelligence.governance import approved_models
                    except ImportError:
                        from intelligence.governance import approved_models  # type: ignore
                    load_settings = _load("config").load_settings
                    return self._json(200, approved_models(load_settings(), store=self.store))
                except Exception as exc:
                    return self._json(500, {"error": {"code": "intelligence_error", "message": str(exc)[:200]}})
            if path == "/api/intelligence/records":
                try:
                    try:
                        from .intelligence.storage import list_records
                    except ImportError:
                        from intelligence.storage import list_records  # type: ignore
                    return self._json(200, {"records": list_records(self.store, 20)})
                except Exception as exc:
                    return self._json(500, {"error": {"code": "intelligence_error", "message": str(exc)[:200]}})
            if path == "/api/intelligence/feedback":
                try:
                    try:
                        from .intelligence.storage import list_feedback
                    except ImportError:
                        from intelligence.storage import list_feedback  # type: ignore
                    return self._json(200, {"feedback": list_feedback(self.store, 50)})
                except Exception as exc:
                    return self._json(500, {"error": {"code": "intelligence_error", "message": str(exc)[:200]}})
            if path.startswith("/api/intelligence/records/operation/"):
                try:
                    try:
                        from .intelligence.storage import get_record_for_operation
                    except ImportError:
                        from intelligence.storage import get_record_for_operation  # type: ignore
                    record = get_record_for_operation(self.store, path.rsplit("/", 1)[-1])
                    if record is None:
                        return self._json(404, {"error": {"code": "not_found", "message": "no verification record for this operation"}})
                    return self._json(200, {"record": record})
                except Exception as exc:
                    return self._json(500, {"error": {"code": "intelligence_error", "message": str(exc)[:200]}})
            if path.startswith("/api/intelligence/records/"):
                try:
                    try:
                        from .intelligence.storage import get_record
                    except ImportError:
                        from intelligence.storage import get_record  # type: ignore
                    record = get_record(self.store, path.rsplit("/", 1)[-1])
                    if record is None:
                        return self._json(404, {"error": {"code": "not_found", "message": "intelligence record not found"}})
                    return self._json(200, {"record": record})
                except Exception as exc:
                    return self._json(500, {"error": {"code": "intelligence_error", "message": str(exc)[:200]}})
            if path.startswith("/api/plans/"):
                plan = self.store.get_plan(path.rsplit("/", 1)[-1])
                if not plan:
                    return self._json(404, {"error": {"code": "not_found", "message": "plan not found"}})
                public = dict(plan)
                public.pop("approval_token", None)
                return self._json(200, {"plan": public})
            if path.startswith("/api/operations/"):
                op = self.store.get_operation(path.rsplit("/", 1)[-1]); return self._json(200 if op else 404, {"operation": op} if op else {"error": {"code": "not_found", "message": "operation not found"}})
            if path == "/" or path == "/index.html":
                return self._static(self._ui_index(), "text/html; charset=utf-8")
            if path.startswith("/assets/"):
                relative = Path(path.removeprefix("/assets/")).as_posix()
                # Renderer code lives beside index.html; licensed artwork lives
                # in the repository assets directory. Both remain read-only.
                asset = (self.frontend / relative).resolve()
                if not asset.is_file(): asset = (self.frontend.parent / "assets" / relative).resolve()
                allowed = (self.frontend.resolve(), (self.frontend.parent / "assets").resolve())
                mime = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}.get(asset.suffix, "application/octet-stream")
                def is_under(candidate: Path, root: Path) -> bool:
                    try:
                        return os.path.commonpath((str(candidate), str(root))) == str(root)
                    except ValueError:
                        return False
                if any(is_under(asset, root) for root in allowed) and asset.is_file(): return self._static(asset, mime)
            return self._json(404, {"error": {"code": "not_found", "message": "route not found"}})
        except (ValueError, PolicyError, json.JSONDecodeError) as exc:
            remote = remote_desktop_error_payload(exc)
            if remote is not None:
                status, code, message = remote
                return self._json(status, {"error": {"code": code, "message": message}})
            return self._json(422, {"error": {"code": "invalid_plan", "message": redact(str(exc)), "exit_code": EXIT_CODES["policy_denied"]}})
        except (sqlite3.IntegrityError, sqlite3.DatabaseError) as exc:
            return self._json(409, {"error": {"code": "persistence_integrity", "message": redact(str(exc)), "exit_code": EXIT_CODES["integrity_failure"]}})
        except Exception as exc:
            return self._json(500, {"error": {"code": "internal_error", "message": redact(str(exc))}})

    def _download_owner_file(
        self,
        path: Path,
        content_type: str,
        filename: str,
        *,
        max_bytes: int,
        expected_size: int,
        expected_sha256: str,
    ) -> None:
        """Verify and stream a package without following links or buffering it."""
        safe_name = _safe_download_filename(filename)
        try:
            with open_owner_binary(path, max_bytes=max_bytes) as (handle, details):
                digest_state = hashlib.sha256()
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest_state.update(chunk)
                if details.st_size != expected_size or not secrets.compare_digest(digest_state.hexdigest(), expected_sha256):
                    return self._json(HTTPStatus.CONFLICT, {"error": {"code": "package_changed", "message": "package changed while preparing the download; retry the build"}})
                handle.seek(0)
                self.send_response(200)
                self._headers(content_type)
                self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
                self.send_header("Content-Length", str(details.st_size))
                self.end_headers()
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        break
        except (OSError, ValueError):
            return self._json(404, {"error": {"code": "not_found", "message": "trusted package file is no longer available; build it again"}})

    def _remote_desktop_stream(self, session_id: str) -> None:
        """Upgrade one authenticated request into the RFB bridge WebSocket.

        Access requires, in order: an accepted browser origin, sidecar
        authentication, and a short-lived single-use ticket bound to this
        session *and* this credential context. The upstream socket is dialled
        only after the engagement scope is re-validated here.
        """
        remote = _load("remote_desktop")
        upgrade = (self.headers.get("Upgrade") or "").strip().lower()
        connection = (self.headers.get("Connection") or "").lower()
        if upgrade != "websocket" or "upgrade" not in connection:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": {"code": "upgrade_required", "message": "this route is a WebSocket endpoint"}})
        if (self.headers.get("Sec-WebSocket-Version") or "").strip() != "13":
            return self._json(
                HTTPStatus.UPGRADE_REQUIRED,
                {"error": {"code": "websocket_version", "message": "WebSocket version 13 is required"}},
                {"Sec-WebSocket-Version": "13"},
            )
        key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        try:
            decoded = base64.b64decode(key, validate=True)
        except Exception:
            decoded = b""
        if len(decoded) != 16 or len(key) > 64:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": {"code": "invalid_websocket_key", "message": "invalid Sec-WebSocket-Key"}})
        # Origin verification is part of _guard_request, but an upgrade must
        # never depend on the caller: fail closed here as well.
        if not self._browser_context_allowed():
            return self._json(HTTPStatus.FORBIDDEN, {"error": {"code": "cross_origin_denied", "message": "cross-origin WebSocket upgrades are not accepted"}})
        if not self._require_auth():
            return
        offered = self.headers.get("Sec-WebSocket-Protocol") or ""
        try:
            ticket = remote.subprotocol_ticket(offered, session_id)
            prepared = self.remote.begin_bridge(session_id, ticket, self._auth_fingerprint(), self.headers.get("Origin") or "")
        except Exception as exc:
            payload = remote_desktop_error_payload(exc)
            if payload is None:
                raise
            status, code, message = payload
            return self._json(status, {"error": {"code": code, "message": message}})
        # Handshake. HTTP/1.1 is required for a browser to accept the upgrade;
        # the connection is closed when the bridge ends.
        self.protocol_version = "HTTP/1.1"
        self.close_connection = True
        try:
            self.connection.settimeout(None)
        except OSError:
            pass
        self.send_response(HTTPStatus.SWITCHING_PROTOCOLS, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", remote.WebSocketConnection.accept_key(key))
        negotiated = remote.negotiate_subprotocol(offered)
        if negotiated:
            self.send_header("Sec-WebSocket-Protocol", negotiated)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        ws = remote.WebSocketConnection(self.connection, self.rfile)
        bridge = remote.RemoteBridge(
            session_id=session_id,
            ws=ws,
            upstream=prepared["upstream"],
            idle_timeout=float(prepared["idle_timeout"]),
            on_activity=None,
        )
        self.remote.bind_bridge(session_id, bridge)
        try:
            bridge.run()
        finally:
            # Idempotent: covers handler-level teardown, window close and STOP ALL.
            bridge.stop("stream_handler_exit")
            self.remote.note_disconnect(session_id, bridge.close_reason or "closed",
                                       unexpected=bridge.unexpected, epoch=prepared.get("epoch"))
        return None

    @staticmethod
    def _inline_script_hashes(data: bytes) -> tuple[str, ...]:
        # CSP hashes use UTF-8 and HTML's newline normalization.
        text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        return tuple(base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
                     for body in re.findall(r"<script\b[^>]*>(.*?)</script\s*>", text, re.I | re.S) if body.strip())

    def _static(self, path: Path, content_type: str) -> None:
        with path.open("rb") as handle:
            details = os.fstat(handle.fileno())
            if not stat.S_ISREG(details.st_mode) or details.st_size > MAX_STATIC_ASSET_BYTES:
                raise OSError("static asset is not a bounded regular file")
            data = handle.read(MAX_STATIC_ASSET_BYTES + 1)
        if len(data) > MAX_STATIC_ASSET_BYTES:
            raise OSError("static asset exceeds the response bound")
        self.send_response(200); self._headers(content_type, self._inline_script_hashes(data) if content_type.startswith("text/html") else ()); self.send_header("Content-Length", str(len(data))); self.end_headers(); self._write(data)

    def do_POST(self) -> None:
        if not self._guard_request(): return
        path = urllib.parse.urlparse(self.path).path
        # A short-lived browser cookie can authorize application requests, but
        # it cannot mint a replacement for itself, rotate the capability, or
        # revoke all sessions. Those operations always require the capability.
        if path in {"/api/auth/session", "/api/auth/revoke-all", "/api/auth/rotate"}:
            if not self._require_auth(capability_only=True):
                return
        elif not self._require_auth():
            return
        try:
            body = self._read_json()
            if path == "/api/auth/session":
                session_id = self._issue_browser_session()
                cookie = self._session_cookie_header(session_id, max_age=BROWSER_SESSION_TTL_SECONDS)
                self._audit_auth_event("auth_session_issued", {
                    "client_ip": self._client_ip(),
                    "token_fingerprint": token_fingerprint(self._effective_token()),
                    "tls": self._is_tls(),
                })
                return self._json(200, {"authenticated": True, "expires_in": BROWSER_SESSION_TTL_SECONDS}, {"Set-Cookie": cookie})
            if path == "/api/auth/logout":
                session_id = self._browser_session_id()
                revoked = self._revoke_browser_session(session_id)
                cookie = self._session_cookie_header("", max_age=0)
                self._audit_auth_event("auth_logout", {
                    "client_ip": self._client_ip(),
                    "session_revoked": revoked,
                })
                return self._json(200, {"logged_out": True, "session_revoked": revoked}, {"Set-Cookie": cookie})
            if path == "/api/auth/revoke-all":
                revoked_count = self._revoke_all_browser_sessions()
                cookie = self._session_cookie_header("", max_age=0)
                self._audit_auth_event("auth_sessions_revoked", {
                    "client_ip": self._client_ip(),
                    "sessions_revoked": revoked_count,
                })
                return self._json(200, {"revoked": True, "sessions_revoked": revoked_count}, {"Set-Cookie": cookie})
            if path == "/api/auth/rotate":
                requested = self._optional_str(body, "new_token")
                new_token, revoked_count = self._rotate_token(requested)
                cookie = self._session_cookie_header("", max_age=0)
                return self._json(200, {
                    "rotated": True,
                    "new_token": new_token,
                    "token_fingerprint": token_fingerprint(new_token),
                    "sessions_revoked": revoked_count,
                }, {"Set-Cookie": cookie})
            if path == "/api/remote-desktop/probe":
                report = self.remote.probe(
                    engagement_id=(self._optional_str(body, "engagement_id") or ""),
                    host=(self._text(body, "host") or ""),
                    protocol=(self._optional_str(body, "protocol") or "vnc"),
                    display=body.get("display"),
                    port=body.get("port"),
                    transport=(self._optional_str(body, "transport") or "tls"),
                    deep=self._flag(body, "deep"),
                    private_address_ack=self._flag(body, "private_address_ack"),
                )
                return self._json(200, {"probe": report})
            if path == "/api/remote-desktop/sessions":
                session = self.remote.create(
                    engagement_id=(self._optional_str(body, "engagement_id") or ""),
                    host=(self._text(body, "host") or ""),
                    protocol=(self._optional_str(body, "protocol") or "vnc"),
                    display=body.get("display"),
                    port=body.get("port"),
                    transport=(self._optional_str(body, "transport") or "tls"),
                    label=(self._optional_str(body, "label") or ""),
                    owner=self._auth_fingerprint()[:16],
                    client_library=(self._optional_str(body, "client_library") or ""),
                )
                return self._json(201, {"session": session})
            if path.startswith("/api/remote-desktop/sessions/"):
                parts = path.split("/")
                session_id = parts[-2] if len(parts) >= 6 else ""
                action = parts[-1] if len(parts) >= 6 else ""
                if len(parts) == 6 and action == "approve":
                    session = self.remote.approve(
                        session_id,
                        confirm=self._flag(body, "confirm"),
                        unencrypted_approved=self._flag(body, "unencrypted_approved"),
                        protected_path_ack=self._flag(body, "protected_path_ack"),
                        private_address_ack=self._flag(body, "private_address_ack"),
                        watch=self._flag(body, "watch"),
                    )
                    return self._json(200, {"session": session})
                if len(parts) == 6 and action == "ticket":
                    ticket = self.remote.issue_ticket(session_id, self._auth_fingerprint())
                    return self._json(200, {"ticket": ticket})
                if len(parts) == 6 and action == "reconnect":
                    return self._json(200, {"session": self.remote.request_reconnect(session_id)})
                if len(parts) == 6 and action == "disconnect":
                    return self._json(200, {"session": self.remote.disconnect(session_id, self._optional_str(body, "reason") or "operator_disconnected")})
                if len(parts) == 6 and action == "close":
                    return self._json(200, {"session": self.remote.close(session_id, self._optional_str(body, "reason") or "operator_closed")})
                if len(parts) == 6 and action == "activity":
                    kind = self._optional_str(body, "kind") or "traffic"
                    if kind not in {"traffic", "input_begin", "input_end", "heartbeat"}:
                        raise PolicyError("unsupported remote-desktop activity kind")
                    return self._json(200, self.remote.mark_activity(session_id, kind))
            if path == "/api/sessions":
                session = self.sessions.create(self._optional_str(body, "name"), self._optional_str(body, "cwd"), self._optional_str(body, "shell"), self._bounded_int(body, "cols", 100, 2, 500), self._bounded_int(body, "rows", 30, 2, 500))
                return self._json(201, {"session": session})
            if path.startswith("/api/sessions/"):
                parts = path.split("/")
                if len(parts) == 5 and parts[-1] == "input":
                    data = self._text(body, "data")
                    if data is None:
                        raise ValueError("session input data is required")
                    session = self.sessions.write(parts[-2], data)
                    return self._json(200, {"session": session})
                if len(parts) == 5 and parts[-1] == "resize":
                    session = self.sessions.resize(parts[-2], self._bounded_int(body, "cols", 100, 2, 500), self._bounded_int(body, "rows", 30, 2, 500))
                    return self._json(200, {"session": session})
                if len(parts) == 5 and parts[-1] == "kill":
                    if not self.sessions.kill(parts[-2]):
                        return self._json(404, {"error": {"code": "not_running", "message": "session is not running"}})
                    return self._json(202, {"kill_requested": True, "session_id": parts[-2]})
            if path == "/api/store/prune":
                result = self.store.prune(self._bounded_int(body, "history_days", 90, 1, 3650), self._bounded_int(body, "output_days", 30, 1, 3650))
                return self._json(200, {"prune": result})
            if path == "/api/store/backup":
                destination = body.get("destination")
                if not isinstance(destination, str) or not destination.strip(): raise ValueError("backup destination is required")
                name = Path(destination.strip()).name
                if not name or name.startswith("."):
                    raise PolicyError("backup filename is required")
                if not name.endswith(".db"):
                    name += ".db"
                dest = self.store.root / "backups" / name
                backup_path = self.store.backup(str(dest), self._flag(body, "overwrite"))
                return self._json(201, {"backup": {"path": str(backup_path), "mode": oct(backup_path.stat().st_mode & 0o777)}})
            if path == "/api/artifacts/analyze":
                path_value = self._text(body, "path")
                if not path_value:
                    raise ValueError("artifact path is required")
                artifact = analyze_path(path_value, self._optional_str(body, "kind") or "auto", allowed_roots=[self.store.root])
                self.store.save_artifact(artifact)
                return self._json(201, {"artifact": artifact})
            if path == "/api/plan":
                request = body.get("request")
                if not isinstance(request, str):
                    raise ValueError("request must be a string")
                plan = build_plan(self.store, request, self._optional_str(body, "cwd"), self._optional_str(body, "engagement_id"), self._flag(body, "offline")); return self._json(200, {"plan": plan})
            if path == "/api/palette":
                run_palette = _load("palette").run_palette
                request = self._text(body, "request")
                if not request:
                    raise ValueError("palette request is required")
                if len(request) > 8000:
                    raise ValueError("palette request is too long")
                settings = _load("config").load_settings()
                result = run_palette(self.store, self.workspace, request, cwd=self._optional_str(body, "cwd"), engagement_id=self._optional_str(body, "engagement_id"), offline=self._flag(body, "offline"), settings=settings)
                return self._json(200, result)
            if path == "/api/assist":
                assist_module = _load("models.assist")
                settings = _load("config").load_settings()
                function = (self._text(body, "function") or "interpret")[:40]
                request_text = (self._text(body, "request") or "")[:1500]
                context = body.get("context") if isinstance(body.get("context"), dict) else {}
                return self._json(200, {"assist": assist_module.assist(function, request_text, context=context, settings=settings)})
            if path == "/api/providers/check":
                providers_manager = _load("providers.manager").manager()
                settings = _load("config").load_settings()
                provider_id = self._text(body, "provider_id")
                if not provider_id:
                    raise ValueError("provider_id is required")
                if _load("providers.catalog").provider_def(provider_id[:64]) is None:
                    raise ValueError("unknown provider: " + provider_id[:64])
                return self._json(200, {"health": providers_manager.health_check(provider_id[:64], settings)})
            if path == "/api/providers/refresh":
                providers_manager = _load("providers.manager").manager()
                settings = _load("config").load_settings()
                provider_id = self._optional_str(body, "provider_id")
                if provider_id and _load("providers.catalog").provider_def(provider_id[:64]) is None:
                    raise ValueError("unknown provider: " + provider_id[:64])
                results: dict[str, Any] = {}
                targets = [provider_id[:64]] if provider_id else [
                    item["id"] for item in providers_manager.providers_snapshot(settings, probe_local=False)["providers"]
                    if item.get("enabled") and (item.get("key_configured") or not item.get("requires_api_key"))
                ]
                for target in targets[:24]:
                    results[target] = providers_manager.health_check(target, settings)
                return self._json(200, {"refresh": results})
            if path == "/api/providers/enable":
                providers_manager = _load("providers.manager").manager()
                provider_id = self._text(body, "provider_id")
                if not provider_id:
                    raise ValueError("provider_id is required")
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    raise ValueError("enabled must be a boolean")
                allow_free = body.get("allow_in_free_mode")
                if allow_free is not None and not isinstance(allow_free, bool):
                    raise ValueError("allow_in_free_mode must be a boolean")
                return self._json(200, {"provider": providers_manager.set_enabled(provider_id[:64], enabled, allow_in_free_mode=allow_free)})
            if path == "/api/providers/select":
                save_settings = _load("config").save_settings
                provider_id = (self._optional_str(body, "provider_id") or "auto")[:64]
                model = (self._optional_str(body, "model") or "")[:200]
                if provider_id != "auto" and _load("providers.catalog").provider_def(provider_id) is None:
                    raise ValueError("unknown provider: " + provider_id)
                if provider_id != "auto":
                    # Free-only protection applies at selection time too: a
                    # knowingly-paid model cannot even be pinned. Pinning a
                    # provider WITHOUT a specific model only needs the
                    # provider-level gate — the per-model $0 check runs again
                    # at dispatch with the live discovered catalog entry, so
                    # an undiscovered catalog (e.g. first run) does not make
                    # an eligible provider unselectable.
                    providers_manager = _load("providers.manager").manager()
                    settings = _load("config").load_settings()
                    policy_module = _load("providers.policy")
                    policy = policy_module.cost_policy(settings)
                    definition = providers_manager._definition(provider_id)
                    overrides = providers_manager._overrides(provider_id)
                    if model:
                        registry_module = _load("providers.registry")
                        entry = next((item for item in registry_module.registry().get_models(provider_id) if item.get("id") == model), None)
                        allowed, reason = policy_module.model_allowed(policy, definition, entry, overrides)
                    else:
                        allowed, reason = policy_module.provider_allowed(policy, definition, overrides)
                    if not allowed:
                        return self._json(403, {"error": {"code": "blocked_by_policy", "message": reason}})
                updated = save_settings({"conversation_provider": provider_id, "conversation_model": model})
                return self._json(200, {"selected": {"provider": provider_id, "model": model}, "settings": updated})
            if path == "/api/providers/gemini":
                providers_manager = _load("providers.manager").manager()
                entry = self._text(body, "entry")
                if not entry:
                    raise ValueError("entry is required (gemini-1, gemini-2, or gemini-3)")
                model = self._optional_str(body, "model")
                key_slot = self._optional_str(body, "key_slot")
                return self._json(200, {"gemini": providers_manager.configure_gemini(entry[:20], model=model, key_slot=key_slot)})
            if path == "/api/providers/warmup":
                providers_manager = _load("providers.manager").manager()
                settings = _load("config").load_settings()
                return self._json(200, {"warmup": providers_manager.warm_up(settings)})
            if path == "/api/providers/consensus":
                providers_manager = _load("providers.manager").manager()
                settings = _load("config").load_settings()
                request_text = self._text(body, "request")
                if not request_text:
                    raise ValueError("request is required")
                return self._json(200, {"consensus": providers_manager.consensus(request_text[:8000], settings)})
            if path == "/api/models/gguf/activate":
                manager = _load("models.manager")
                filename = self._text(body, "file") or self._text(body, "name") or ""
                role = (self._text(body, "role") or "primary")[:20]
                try:
                    preference = manager.activate_gguf(filename, role)
                except ValueError as exc:
                    return self._json(400, {"error": {"code": "invalid_request", "message": str(exc)[:240]}})
                except PolicyError as exc:
                    return self._json(409, {"error": {"code": "unavailable", "message": str(exc)[:240]}})
                return self._json(200, {"preference": preference})
            if path == "/api/models/gguf/import":
                manager = _load("models.manager")
                paths = body.get("paths")
                if not isinstance(paths, list):
                    raise ValueError("paths must be a list")
                try:
                    imported = manager.import_local_models(paths)
                except ValueError as exc:
                    return self._json(400, {"error": {"code": "invalid_request", "message": str(exc)[:240]}})
                return self._json(200, {"import": imported})
            if path == "/api/llamafile/install":
                llamafile = _load("models.llamafile")
                settings = _load("config").load_settings()
                return self._json(200, {"install": llamafile.install(self._flag(body, "confirm"), settings)})
            if path == "/api/llamafile/install/cancel":
                llamafile = _load("models.llamafile")
                return self._json(200, {"install": llamafile.cancel_install()})
            if path == "/api/llamafile/import":
                llamafile = _load("models.llamafile")
                source = self._text(body, "path") or self._text(body, "source") or ""
                try:
                    imported = llamafile.import_model(source)
                except ValueError as exc:
                    return self._json(400, {"error": {"code": "invalid_request", "message": str(exc)[:240]}})
                except PolicyError as exc:
                    return self._json(409, {"error": {"code": "unavailable", "message": str(exc)[:240]}})
                return self._json(200, {"import": imported})
            if path == "/api/llamafile/server/start":
                llamafile = _load("models.llamafile")
                settings = _load("config").load_settings()
                try:
                    started = llamafile.server_start(self._optional_str(body, "model"), settings)
                except ValueError as exc:
                    return self._json(400, {"error": {"code": "invalid_request", "message": str(exc)[:240]}})
                except PolicyError as exc:
                    return self._json(409, {"error": {"code": "unavailable", "message": str(exc)[:240]}})
                return self._json(200, {"server": started})
            if path == "/api/llamafile/server/stop":
                llamafile = _load("models.llamafile")
                return self._json(200, {"server": llamafile.server_stop()})
            if path == "/api/llamafile/models/activate":
                llamafile = _load("models.llamafile")
                name = self._text(body, "model") or self._text(body, "name") or ""
                try:
                    preference = llamafile.activate_model(name)
                except ValueError as exc:
                    return self._json(400, {"error": {"code": "invalid_request", "message": str(exc)[:240]}})
                except PolicyError as exc:
                    return self._json(409, {"error": {"code": "unavailable", "message": str(exc)[:240]}})
                return self._json(200, {"preference": preference})
            if path == "/api/llamafile/models/remove":
                llamafile = _load("models.llamafile")
                name = self._text(body, "model") or self._text(body, "name") or ""
                try:
                    removed = llamafile.remove_model(name)
                except ValueError as exc:
                    return self._json(400, {"error": {"code": "invalid_request", "message": str(exc)[:240]}})
                except PolicyError as exc:
                    return self._json(409, {"error": {"code": "unavailable", "message": str(exc)[:240]}})
                return self._json(200, {"removed": removed})
            if path == "/api/agents/upstream/refresh":
                upstream = _load("agents.upstream")
                settings = _load("config").load_settings()
                agent = self._optional_str(body, "agent")
                if agent is not None and (len(agent) > 40 or not agent.replace("-", "").replace("_", "").isalnum()):
                    raise ValueError("agent id is invalid")
                return self._json(200, {"refresh": upstream.refresh(agent, offline=settings.get("offline") is True)})
            if path == "/api/execute":
                plan_id = self._optional_str(body, "plan_id")
                if not plan_id:
                    raise ValueError("plan_id is required")
                plan = self.store.get_plan(plan_id)
                if not plan: return self._json(404, {"error": {"code": "not_found", "message": "plan not found"}})
                settings = _load("config").load_settings()
                offline = settings.get("offline") is True or self._flag(body, "offline")
                # HTTP never grants UID 0 override; only an explicit CLI --allow-root may.
                op = self.executor.start(plan, self._flag(body, "confirm"), self._text(body, "approval_token"), False, offline, settings=settings); return self._json(202, {"operation": op})
            if path == "/api/engagements":
                raw_targets = body.get("targets", [])
                if raw_targets is None:
                    raw_targets = []
                if not isinstance(raw_targets, list) or not all(isinstance(x, str) and x.strip() for x in raw_targets):
                    raise ValueError("targets must be a list of non-empty strings")
                targets = [normalize_target(x) for x in raw_targets]
                if not targets or len(targets) > 100: raise PolicyError("provide between 1 and 100 canonical targets")
                raw_classes = body.get("classes")
                if raw_classes is None:
                    raw_classes = ["reconnaissance"]
                if not isinstance(raw_classes, list) or not all(isinstance(x, str) and x for x in raw_classes):
                    raise ValueError("classes must be a list of non-empty strings")
                excluded = body.get("excluded_targets")
                if excluded is None:
                    excluded = []
                if not isinstance(excluded, list) or not all(isinstance(x, str) and x.strip() for x in excluded):
                    raise ValueError("excluded_targets must be a list of non-empty strings")
                if len(excluded) > 100:
                    raise ValueError("excluded_targets may contain at most 100 entries")
                canonical_excluded = [normalize_target(x) for x in excluded]
                environment = self._optional_str(body, "environment") or ""
                owner = self._optional_str(body, "owner") or ""
                expires = parse_expiry(body.get("expires_at"), default_seconds=24 * 3600)
                item = {"schema_version": SCHEMA_VERSION, "id": secrets.token_hex(16), "created_at": now_iso(), "expires_at": expires, "name": redact(self._optional_str(body, "name") or "Authorized assessment")[:160], "authorization": redact(self._optional_str(body, "authorization") or "operator-declared authorization")[:500], "targets": targets, "classes": [redact(x)[:80] for x in raw_classes[:20]], "status": "active"}
                self.workspace.create_engagement(item, canonical_excluded, environment, owner)
                item = self.workspace.enrich_engagement(item)
                return self._json(201, {"engagement": item})
            if path.startswith("/api/operations/") and path.endswith("/approve"):
                operation_id = path.split("/")[-2]
                operation = self.executor.approve_preflight(operation_id, self._flag(body, "confirm"), self._text(body, "approval_token"), self._text(body, "preflight_digest"))
                return self._json(202, {"operation": operation})
            if path.startswith("/api/operations/") and path.endswith("/cancel"):
                operation_id = path.split("/")[-2]
                if not self.executor.cancel(operation_id):
                    return self._json(404, {"error": {"code": "not_running", "message": "operation is not running"}})
                return self._json(202, {"cancel_requested": True, "operation_id": operation_id})
            if path == "/api/arbitration/feedback":
                candidate_id = self._text(body, "candidate_id")
                feedback_type = self._text(body, "feedback_type")
                score_delta = float(body.get("score_delta", 0.0))
                message_id = self._optional_str(body, "message_id")
                operation_id = self._optional_str(body, "operation_id")
                comment = self._optional_str(body, "comment")
                if hasattr(self.workspace, "record_candidate_feedback"):
                    rec = self.workspace.record_candidate_feedback(
                        candidate_id, feedback_type, score_delta,
                        message_id=message_id, operation_id=operation_id, comment=comment
                    )
                    return self._json(201, {"saved": True, "feedback": rec})
                return self._json(201, {"saved": True})
            if path == "/api/intelligence/verify":
                objective = body.get("objective") or body.get("request")
                if not isinstance(objective, str) or not objective.strip():
                    raise ValueError("objective must be a non-empty string")
                load_settings = _load("config").load_settings
                settings = load_settings()
                # Only records actually stored by the deterministic pipeline may
                # become observed execution evidence. Never accept model- or
                # caller-fabricated tool outputs, Guardian verdicts or calculations.
                stored_operation = None
                stored_plan = None
                derived_guardian = None
                supplied_op = body.get("operation")
                if isinstance(supplied_op, dict) and isinstance(supplied_op.get("id"), str):
                    stored_operation = self.store.get_operation(supplied_op["id"])
                supplied_plan = body.get("plan")
                if isinstance(supplied_plan, dict) and isinstance(supplied_plan.get("id"), str):
                    stored_plan = self.store.get_plan(supplied_plan["id"])
                    if stored_plan:
                        stored_plan = dict(stored_plan)
                        stored_plan.pop("approval_token", None)
                        try:
                            try:
                                from .security.guardian import evaluate as guardian_evaluate
                            except ImportError:
                                from security.guardian import evaluate as guardian_evaluate  # type: ignore
                            engagement = self.store.get_engagement(stored_plan.get("engagement_id")) if stored_plan.get("engagement_id") else None
                            derived_guardian = guardian_evaluate(stored_plan, settings, engagement)
                        except Exception:
                            derived_guardian = None
                conversation_id = self._optional_str(body, "conversation_id")
                if conversation_id and self.workspace and not self.workspace.get_conversation(conversation_id):
                    conversation_id = None
                try:
                    try:
                        from .intelligence.engine import IntelligenceEngine
                    except ImportError:
                        from intelligence.engine import IntelligenceEngine  # type: ignore
                    engine = IntelligenceEngine()
                    record = engine.analyse(
                        objective.strip()[:8000],
                        settings=settings,
                        explicit_profile=self._optional_str(body, "profile"),
                        operation=stored_operation,
                        plan=stored_plan,
                        guardian=derived_guardian,
                        user_files=body.get("user_files") if isinstance(body.get("user_files"), list) else None,
                        application_records=body.get("application_records") if isinstance(body.get("application_records"), list) else None,
                        retrieved_documents=body.get("retrieved_documents") if isinstance(body.get("retrieved_documents"), list) else None,
                        requires_verification=self._flag(body, "requires_verification"),
                        store=self.store,
                        conversation_id=conversation_id,
                    )
                except Exception as exc:
                    return self._json(500, {"error": {"code": "intelligence_error", "message": str(exc)[:240]}})
                return self._json(200, {
                    "record": record.to_dict(),
                    "answer": record.synthesis.answer if record.synthesis else "",
                    "verification_status": (record.triangulation.outcome if record.triangulation else "INSUFFICIENT_EVIDENCE"),
                })
            if path == "/api/intelligence/feedback":
                try:
                    try:
                        from .intelligence.feedback import FeedbackEngine
                    except ImportError:
                        from intelligence.feedback import FeedbackEngine  # type: ignore
                    if self._flag(body, "reviewed"):
                        raise ValueError("reviewed feedback requires explicit human review, not direct API submission")
                    feedback = FeedbackEngine(self.store).record(
                        record_id=self._text(body, "record_id"),
                        category=self._text(body, "category"),
                        comment=self._optional_str(body, "comment") or "",
                        rating=int(body["rating"]) if body.get("rating") is not None else None,
                        claim_ids=body.get("claim_ids") if isinstance(body.get("claim_ids"), list) else None,
                        evidence_ids=body.get("evidence_ids") if isinstance(body.get("evidence_ids"), list) else None,
                    )
                except ValueError as exc:
                    return self._json(400, {"error": {"code": "bad_request", "message": str(exc)[:200]}})
                return self._json(201, {"saved": True, "feedback": feedback})
            if path == "/api/feedback":
                rating = self._bounded_int(body, "rating", 1, 1, 5)
                correction = redact(self._optional_str(body, "correction") or "")[:2000]
                feedback = self.store.save_feedback(self._optional_str(body, "operation_id"), rating, correction)
                candidate_id = self._optional_str(body, "candidate_id")
                if candidate_id and hasattr(self.workspace, "record_candidate_feedback"):
                    delta = 10.0 if rating >= 4 else (-15.0 if rating <= 2 else 0.0)
                    try:
                        self.workspace.record_candidate_feedback(
                            candidate_id, "rating", delta,
                            message_id=self._optional_str(body, "message_id"),
                            operation_id=self._optional_str(body, "operation_id"),
                            comment=correction
                        )
                    except Exception:
                        pass
                return self._json(201, {"saved": True, "feedback": feedback})
            if path == "/api/workspace/turn":
                load_settings = _load("config").load_settings
                run_turn = _load("orchestrate").run_turn
                request = body.get("request")
                if not isinstance(request, str) or not request.strip():
                    raise ValueError("request must be a string")
                if len(request) > 8000:
                    raise ValueError("request is too long")
                settings = load_settings()
                if self._flag(body, "offline"):
                    settings["offline"] = True
                self._local_ai_options(body, settings)
                result = run_turn(self.store, self.workspace, self.executor, request.strip(), cwd=self._optional_str(body, "cwd"), engagement_id=self._optional_str(body, "engagement_id"), conversation_id=self._optional_str(body, "conversation_id"), settings=settings, confirm=self._flag(body, "confirm"), approval_token=self._text(body, "approval_token"))
                return self._json(200, result)
            if path == "/api/agent/runs":
                agent = _load("agent_mode")
                load_settings = _load("config").load_settings
                goal = body.get("goal")
                if not isinstance(goal, str) or not goal.strip():
                    raise ValueError("goal must be a string")
                settings = load_settings()
                if self._flag(body, "offline"):
                    settings["offline"] = True
                self._local_ai_options(body, settings)
                try:
                    result = agent.start_run(self.store, self.workspace, self.executor, goal.strip(), max_steps=body.get("max_steps", agent.DEFAULT_MAX_STEPS), cwd=self._optional_str(body, "cwd"), engagement_id=self._optional_str(body, "engagement_id"), conversation_id=self._optional_str(body, "conversation_id"), settings=settings)
                except RuntimeError as exc:
                    return self._json(409, {"error": {"code": "run_active", "message": str(exc)}})
                return self._json(202, result)
            if path.startswith("/api/agent/runs/") and path.endswith("/approve"):
                agent = _load("agent_mode")
                run_id = path.split("/")[-2]
                try:
                    result = agent.approve_run(self.store, self.workspace, self.executor, run_id, self._optional_str(body, "plan_id"), self._flag(body, "confirm"))
                except LookupError:
                    return self._json(404, {"error": {"code": "not_found", "message": "agent run not found"}})
                except RuntimeError as exc:
                    return self._json(409, {"error": {"code": "not_resumable", "message": str(exc)}})
                return self._json(200, result)
            if path.startswith("/api/agent/runs/") and path.endswith("/stop"):
                agent = _load("agent_mode")
                run_id = path.split("/")[-2]
                try:
                    result = agent.stop_run(self.store, self.executor, run_id)
                except LookupError:
                    return self._json(404, {"error": {"code": "not_found", "message": "agent run not found"}})
                return self._json(200, result)
            if path == "/api/conversations":
                title = self._optional_str(body, "title") or "New conversation"
                return self._json(201, {"conversation": self.workspace.create_conversation(title)})
            if path.startswith("/api/conversations/") and path.endswith("/rename"):
                item = self.workspace.rename_conversation(path.split("/")[-2], self._text(body, "title") or "")
                if not item:
                    return self._json(404, {"error": {"code": "not_found", "message": "conversation not found"}})
                return self._json(200, {"conversation": item})
            if path.startswith("/api/conversations/") and path.endswith("/archive"):
                if not self.workspace.archive_conversation(path.split("/")[-2]):
                    return self._json(404, {"error": {"code": "not_found", "message": "conversation not found"}})
                return self._json(200, {"archived": True})
            if path.startswith("/api/conversations/") and path.endswith("/delete"):
                if not self.workspace.delete_conversation(path.split("/")[-2]):
                    return self._json(404, {"error": {"code": "not_found", "message": "conversation not found"}})
                return self._json(200, {"deleted": True})
            if path.startswith("/api/conversations/") and path.endswith("/edit"):
                parts = path.split("/")
                # Renderer sends /api/conversations/<cid>/messages/<mid>/edit.
                if len(parts) != 7 or parts[1] != "api" or parts[2] != "conversations" or parts[4] != "messages" or parts[6] != "edit":
                    return self._json(404, {"error": {"code": "not_found", "message": "route not found"}})
                branch = self.workspace.edit_and_branch(parts[3], parts[5], self._text(body, "content") or "")
                return self._json(201, {"conversation": branch, "messages": self.workspace.list_messages(branch["id"])})
            if path.startswith("/api/engagements/") and path.endswith("/close"):
                eng_id = path.split("/")[-2]
                if not self.store.close_engagement(eng_id):
                    return self._json(404, {"error": {"code": "not_found", "message": "engagement not found or already closed"}})
                return self._json(200, {"engagement": self.workspace.enrich_engagement(self.store.get_engagement(eng_id))})
            if path.startswith("/api/plans/") and path.endswith("/reject"):
                plan_id = path.split("/")[-2]
                result = self.workspace.reject_task_plan(plan_id, self._optional_str(body, "task_id"), self.executor)
                if not result.get("rejected") and not result.get("task"):
                    return self._json(404, {"error": {"code": "not_found", "message": "plan not found or not rejectable"}})
                return self._json(200, {"rejected": True, "plan_id": plan_id, "task": result.get("task")})
            if path.startswith("/api/tasks/") and path.endswith("/pause"):
                task = self.workspace.pause_task(path.split("/")[-2], self.executor)
                if not task:
                    return self._json(404, {"error": {"code": "not_found", "message": "task not found"}})
                return self._json(200, {"task": task})
            if path == "/api/secrets":
                put = _load("secretstore").put
                slot = self._text(body, "slot")
                value = body.get("value", "")
                if not slot:
                    raise ValueError("slot is required")
                if value is None:
                    value = ""
                if not isinstance(value, str):
                    raise ValueError("value must be a string")
                if len(value) > 4096:
                    raise ValueError("value exceeds maximum length (4096)")
                if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in value):
                    raise ValueError("value must not contain control characters")
                return self._json(200, {"secrets": put(slot, value)})
            if path == "/api/memory":
                title = (self._text(body, "title") or "").strip()
                content = (self._text(body, "body") or self._text(body, "content") or "").strip()
                kind = (self._text(body, "kind") or "knowledge").strip().lower()[:32] or "knowledge"
                if not title or not content:
                    raise ValueError("memory title and body are required")
                if len(title) > 200 or len(content) > 8000:
                    raise ValueError("memory title or body is too long")
                if kind not in {"conversation", "task", "knowledge", "tool", "agent", "experience", "procedure"}:
                    raise ValueError("memory kind must be conversation, task, knowledge, tool, agent, experience, or procedure")
                return self._json(201, {"memory": self.workspace.add_memory(kind, title[:200], content[:8000])})
            if path == "/api/refresh":
                started = time.monotonic()
                clear_probe_caches()
                summary = _fresh_probe_summary(self)
                self.store.append_audit("refresh_all", summary)
                summary["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                return self._json(200, {"refresh": summary, "backend": "online"})
            if path == "/api/control/stop-all":
                stop_all = _load("orchestrate").stop_all
                result = stop_all(self.executor, self.sessions, self.workspace, remote=self.remote)
                self.store.append_audit("stop_all", result)
                return self._json(202, {"stop": result})
            if path == "/api/settings":
                save_settings = _load("config").save_settings
                return self._json(200, {"settings": save_settings(body if isinstance(body, dict) else {})})
            if path.startswith("/api/local-ai/"):
                return self._local_ai_post(path, body)
            if path == "/api/ollama/install":
                manager = _load("models.manager")
                confirmed = self._flag(body, "confirm")
                if not confirmed:
                    # Preserve the manager's canonical permission response and
                    # never create even a prerequisite plan without consent.
                    return self._json(200, {"install": manager.install_ollama(False)})
                runtime = manager.runtime_status()
                platform = runtime.get("platform") or {}
                if (not runtime.get("installed") and not platform.get("zstd_available")
                        and not platform.get("offline")):
                    # Current upstream archives require zstd. Prepare its exact
                    # reviewed apt plan before starting a multi-gigabyte download;
                    # the operator still authenticates and approves in the secure
                    # installation PTY, then explicitly retries this install.
                    planned = self._dependency_plan(body, custom_package="zstd")
                    proposal = planned.pop("install")
                    return self._json(200, {
                        **planned,
                        "prerequisite": proposal,
                        "install": {
                            "status": "dependency_required",
                            "dependency": "zstd",
                            "step": "Install the reviewed zstd prerequisite, then retry Ollama.",
                        },
                    })
                return self._json(200, {"install": manager.install_ollama(True)})
            if path == "/api/ollama/install/cancel":
                manager = _load("models.manager")
                return self._json(200, {"install": manager.cancel_install()})
            if path == "/api/ollama/server/start":
                manager = _load("models.manager")
                return self._json(200, {"server": manager.start_server()})
            if path == "/api/ollama/server/stop":
                manager = _load("models.manager")
                return self._json(200, {"server": manager.stop_server()})
            if path == "/api/ollama/models/pull":
                manager = _load("models.manager")
                name = self._text(body, "name")
                if not name:
                    raise ValueError("model name is required")
                role = self._optional_str(body, "role") or "none"
                download = manager.pull_model(name, role=role)
                preference = None
                if role != "none":
                    preference = {
                        "role": role, "setting": {
                            "primary": "model_primary", "planner": "model_planner",
                            "fast": "model_fast", "specialist": "model_specialist",
                        }.get(role), "model": name.strip(), "state": download.get("preference_state"),
                    }
                return self._json(202, {"download": download, "preference": preference})
            if path == "/api/ollama/models/activate":
                manager = _load("models.manager")
                name = self._text(body, "name")
                role = self._text(body, "role")
                if not name or not role:
                    raise ValueError("model name and advisory role are required")
                return self._json(200, {"preference": manager.activate_model(name, role)})
            if path == "/api/ollama/models/cancel":
                manager = _load("models.manager")
                name = self._text(body, "name")
                if not name:
                    raise ValueError("model name is required")
                return self._json(200, {"download": manager.cancel_download(name)})
            if path == "/api/ollama/models/remove":
                manager = _load("models.manager")
                name = self._text(body, "name")
                if not name:
                    raise ValueError("model name is required")
                return self._json(200, manager.remove_model(name))
            if path == "/api/setup/complete":
                save_settings = _load("config").save_settings
                return self._json(200, {"settings": save_settings({"first_run_complete": True})})
            if path == "/api/dependencies/execute":
                plan_id = self._text(body, "plan_id")
                if not plan_id or not re.fullmatch(r"[0-9a-f]{64}", plan_id):
                    raise ValueError("a valid dependency plan id is required")
                plan = self.store.get_plan(plan_id)
                if not plan:
                    return self._json(404, {"error": {"code": "not_found", "message": "dependency plan not found"}})
                root_commands = [item for item in plan.get("commands", []) if item.get("privilege") == "root-required"]
                if (
                    plan.get("kind") != "package_operation"
                    or plan.get("status") not in {"planned", "approved"}
                    or len(root_commands) != 1
                    or root_commands[0].get("adapter_id") != "linux.packages.apt"
                ):
                    raise PolicyError("only an unstarted reviewed apt dependency plan can open an installation terminal")
                cli_path = Path(__file__).resolve().parent.parent / "cli" / "vortex.py"
                cli_details = cli_path.lstat()
                app_root = Path(__file__).resolve().parent.parent
                if (
                    not stat.S_ISREG(cli_details.st_mode)
                    or cli_details.st_uid not in {0, os.geteuid()}
                    or stat.S_IMODE(cli_details.st_mode) & 0o022
                    or cli_path.resolve(strict=True).parent != (app_root / "cli").resolve(strict=True)
                ):
                    raise PermissionError("the reviewed Vortex Terminal CLI entry point is unavailable or unsafe")
                python = trusted_python_runtime()
                command = [python["realpath"], str(cli_path), "run", plan_id]
                with self.sessions.lock:
                    if any(item.get("status") == "running" and item.get("command") == command for item in self.sessions.sessions.values()):
                        raise PolicyError("this dependency plan already has an active installation terminal")
                    session = self.sessions.create(
                        "Dependency installation", plan.get("cwd"), None,
                        self._bounded_int(body, "cols", 100, 2, 500),
                        self._bounded_int(body, "rows", 30, 2, 500),
                        command=command,
                    )
                self.store.append_audit("dependency_install_terminal_started", {"plan_id": plan_id, "session_id": session["id"]})
                return self._json(201, {"session": session, "plan_id": plan_id, "interactive_confirmation": True})
            if path == "/api/dependencies/plan":
                result = self._dependency_plan(
                    body,
                    item_id=self._optional_str(body, "id"),
                    custom_package=self._optional_str(body, "package"),
                )
                return self._json(200, result)
            if path.startswith("/api/tasks/") and path.endswith("/resume"):
                load_settings = _load("config").load_settings
                run_turn = _load("orchestrate").run_turn
                task = self.workspace.get_task(path.split("/")[-2])
                if not task:
                    return self._json(404, {"error": {"code": "not_found", "message": "task not found"}})
                cancel_task_operation(self.executor, task)
                result = run_turn(self.store, self.workspace, self.executor, task["request"], cwd=self._optional_str(body, "cwd"), engagement_id=task.get("engagement_id"), conversation_id=task.get("conversation_id"), settings=load_settings())
                return self._json(200, result)
            if path.startswith("/api/tasks/") and path.endswith("/restart"):
                load_settings = _load("config").load_settings
                run_turn = _load("orchestrate").run_turn
                task = self.workspace.get_task(path.split("/")[-2])
                if not task:
                    return self._json(404, {"error": {"code": "not_found", "message": "task not found"}})
                cancel_task_operation(self.executor, task)
                self.workspace.update_task(task["id"], state="CANCELLED")
                result = run_turn(self.store, self.workspace, self.executor, task["request"], cwd=self._optional_str(body, "cwd"), engagement_id=task.get("engagement_id"), conversation_id=task.get("conversation_id"), settings=load_settings())
                return self._json(200, result)
            if path.startswith("/api/tasks/") and path.endswith("/delete"):
                cancel_task_operation(self.executor, self.workspace.get_task(path.split("/")[-2]))
                task = self.workspace.delete_task(path.split("/")[-2])
                if not task:
                    return self._json(404, {"error": {"code": "not_found", "message": "task not found"}})
                return self._json(200, {"task": task})
            if path.startswith("/api/reports/") and path.endswith("/delete"):
                report_id = path.split("/")[-2]
                if not self.workspace.delete_report(report_id):
                    return self._json(404, {"error": {"code": "not_found", "message": "report not found"}})
                return self._json(200, {"deleted": True, "license": "MIT"})
            if path.startswith("/api/reports/") and path.endswith("/rename"):
                report_id = path.split("/")[-2]
                item = self.workspace.rename_report(report_id, self._text(body, "title") or "")
                if not item:
                    return self._json(404, {"error": {"code": "not_found", "message": "report not found"}})
                return self._json(200, {"report": item})
            if path.startswith("/api/reports/") and path.endswith("/edit"):
                report_id = path.split("/")[-2]
                notes = self._optional_str(body, "notes")
                title = self._optional_str(body, "title")
                item = self.workspace.edit_report(report_id, title=title, notes=notes)
                if not item:
                    return self._json(404, {"error": {"code": "not_found", "message": "report not found"}})
                return self._json(200, {"report": item})
            if path.startswith("/api/operations/") and path.endswith("/complete-task"):
                finish_task = _load("orchestrate").finish_task
                operation_id = path.split("/")[-2]
                task_id = self._optional_str(body, "task_id")
                if not task_id:
                    raise ValueError("task_id is required")
                operation = self.store.get_operation(operation_id)
                if not operation:
                    return self._json(404, {"error": {"code": "not_found", "message": "operation not found"}})
                task = self.workspace.get_task(task_id)
                if not task:
                    return self._json(404, {"error": {"code": "not_found", "message": "task not found"}})
                if task.get("operation_id") != operation_id:
                    raise PolicyError("task is not bound to this operation")
                if not operation.get("plan_id") or task.get("plan_id") != operation.get("plan_id"):
                    raise PolicyError("task is not bound to this plan")
                if operation.get("status") in {"started", "running", "awaiting_confirmation"}:
                    raise PolicyError("an active operation cannot be finalized manually")
                plan = self.store.get_plan(operation["plan_id"])
                if not plan:
                    raise PolicyError("operation plan was not found")
                report = finish_task(self.workspace, task_id, operation, plan)
                return self._json(200, {"operation": operation, "report": report, "task": self.workspace.get_task(task_id)})
            if path == "/api/tools/host/rescan":
                _invalidate_probe_lookups()
                _HOST_TOOLS_CACHE.invalidate("scan")
                try:
                    _load("tools.hostscan").invalidate_host_scan_cache()
                except Exception:
                    pass
                scan = _load("tools.hostscan").scan_host_tools(persist=True, use_cache=False)
                try:
                    access = _load("config").load_settings().get("host_tool_access") is True
                except Exception:
                    access = False
                return self._json(200, {"host_tools": scan, "host_tool_access": access})
            if path == "/api/mobile/apk":
                builder = _load("mobile.apkbuild")
                url = self._sidecar_url_from_request(body)
                result = builder.build_apk(sidecar_url=url)
                return self._json(201, {"apk": result, "license": "MIT"})
            if path == "/api/desktop/deb":
                builder = _load("debbuild")
                result = builder.build_deb()
                return self._json(201, {"deb": result, "license": "MIT"})
            return self._json(404, {"error": {"code": "not_found", "message": "route not found"}})
        except PermissionError as exc:
            return self._json(403, {"error": {"code": "confirmation_or_privilege", "message": str(exc), "exit_code": EXIT_CODES["confirmation_required"]}})
        except FileExistsError as exc:
            return self._json(409, {"error": {"code": "already_exists", "message": redact(str(exc)), "exit_code": EXIT_CODES["incompatible_state"]}})
        except TimeoutError as exc:
            return self._json(409, {"error": {"code": "expired", "message": str(exc), "exit_code": EXIT_CODES["timeout"]}})
        except UnsupportedMediaType as exc:
            return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": {"code": "unsupported_media_type", "message": str(exc)}})
        except (ValueError, PolicyError, json.JSONDecodeError) as exc:
            remote = remote_desktop_error_payload(exc)
            if remote is not None:
                status, code, message = remote
                return self._json(status, {"error": {"code": code, "message": message}})
            return self._json(422, {"error": {"code": "invalid_plan", "message": redact(str(exc)), "exit_code": EXIT_CODES["policy_denied"]}})
        except (sqlite3.IntegrityError, sqlite3.DatabaseError) as exc:
            return self._json(409, {"error": {"code": "persistence_integrity", "message": redact(str(exc)), "exit_code": EXIT_CODES["integrity_failure"]}})
        except Exception as exc:
            return self._json(500, {"error": {"code": "internal_error", "message": redact(str(exc))}})


def _loopback_bind(host: str) -> bool:
    value = str(host or "").strip().rstrip(".").lower()
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def validate_bind_security(
    host: str,
    token: str | None,
    *,
    tls_cert: str | None = None,
    tls_key: str | None = None,
    allow_terminated_tls: bool = False,
) -> None:
    """Fail closed before a sidecar can expose host authority locally or remotely."""
    if not isinstance(host, str) or not host.strip() or any(char in host for char in "\x00\r\n/\\"):
        raise ValueError("invalid sidecar bind host")
    # Phase 1 invariant: sidecar authentication is mandatory even on loopback.
    validate_sidecar_token(token)
    has_cert = bool(tls_cert)
    has_key = bool(tls_key)
    if has_cert != has_key:
        raise ValueError("both --tls-cert and --tls-key must be supplied together")
    if has_cert and has_key:
        _validate_tls_file(tls_cert, label="TLS certificate", require_private_mode=False)
        _validate_tls_file(tls_key, label="TLS private key", require_private_mode=True)
    if not _loopback_bind(host) and not (has_cert and has_key) and not allow_terminated_tls:
        raise ValueError(
            "non-loopback sidecar binds require TLS (--tls-cert and --tls-key) "
            "or explicit --allow-terminated-tls behind a trusted TLS-terminating proxy"
        )


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server with a finite slow-client concurrency budget."""
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64
    # A loopback workbench is restarted often (upgrades, repairs, second
    # clicks on the menu entry): allow rebinding past TIME_WAIT instead of
    # failing with EADDRINUSE for a minute after every restart. Two live
    # servers still conflict — only dead sockets are recycled.
    allow_reuse_address = True

    def __init__(self, *args: Any, max_request_threads: int = 64, **kwargs: Any):
        self._request_slots = threading.BoundedSemaphore(max(1, min(int(max_request_threads), 256)))
        self.browser_sessions: dict[str, tuple[float, bytes]] = {}
        self.browser_sessions_lock = threading.Lock()
        self.auth_rate_limiter = AuthRateLimiter()
        self._audit_fail_state: dict[str, tuple[float, int]] = {}
        self._audit_fail_lock = threading.Lock()
        self._token_lock = threading.Lock()
        self.token: str | None = None
        self.tls_enabled: bool = False
        self.bind_host: str = "127.0.0.1"
        self.bind_port: int = 0
        self.runtime_file: Path | None = None
        super().__init__(*args, **kwargs)
        if isinstance(self.server_address, tuple) and len(self.server_address) >= 2:
            self.bind_host = str(self.server_address[0])
            self.bind_port = int(self.server_address[1])

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


def sidecar_server(
    host: str,
    port: int,
    handler: type[VortexHandler],
    *,
    tls_cert: str | None = None,
    tls_key: str | None = None,
) -> BoundedThreadingHTTPServer:
    """Create a sidecar server using the socket family required by ``host``.

    ``ThreadingHTTPServer`` defaults to AF_INET even though the bind validator
    accepts the IPv6 loopback address.  Select AF_INET6 explicitly so
    ``vortex serve --bind-host ::1`` is a real supported loopback deployment
    rather than an address-family error after validation succeeds.
    """
    tls_context = build_tls_context(tls_cert, tls_key) if (tls_cert and tls_key) else None
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        address = None
    if address is not None and address.version == 6:
        class IPv6BoundedThreadingHTTPServer(BoundedThreadingHTTPServer):
            address_family = socket.AF_INET6
        server: BoundedThreadingHTTPServer = IPv6BoundedThreadingHTTPServer((host, port), handler)
    else:
        server = BoundedThreadingHTTPServer((host, port), handler)
    if tls_context is not None:
        try:
            server.socket = tls_context.wrap_socket(server.socket, server_side=True)
            server.tls_enabled = True
        except Exception:
            server.server_close()
            raise
    server.bind_host = host
    server.bind_port = int(server.server_port)
    return server


def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str | None = None,
    frame_hosts: list[str] | None = None,
    *,
    tls_cert: str | None = None,
    tls_key: str | None = None,
    allow_terminated_tls: bool = False,
    print_token: bool = False,
) -> None:
    auto_generated = token is None
    if auto_generated:
        token = generate_sidecar_token()
    validate_bind_security(
        host,
        token,
        tls_cert=tls_cert,
        tls_key=tls_key,
        allow_terminated_tls=allow_terminated_tls,
    )
    assert token is not None
    store = Store()
    try:
        from .workspace import Workspace
    except ImportError:
        from workspace import Workspace
    handler = VortexHandler
    handler.store = store
    handler.executor = ExecutionManager(store)
    handler.sessions = SessionManager(store)
    handler.remote = _load("remote_desktop").RemoteDesktopManager(store, audit=store.append_audit)
    handler.workspace = Workspace(store)
    handler.executor.workspace = handler.workspace
    handler.frontend = Path(__file__).resolve().parent.parent / "frontend"
    handler.token = None
    handler.allow_remote_host = not _loopback_bind(host)
    handler.frame_hosts = list(frame_hosts or [])
    server: BoundedThreadingHTTPServer | None = None
    runtime_file: Path | None = None
    try:
        # ExecutionManager has already closed operations abandoned by a previous
        # sidecar; pause tasks that were waiting on them instead of showing a
        # task stuck in EXECUTING forever.
        try:
            handler.workspace.reconcile_orphaned_tasks()
            _load("models.orchestrator").reconcile_reviews(handler.store)
        except (OSError, sqlite3.Error):
            pass
        try:
            server = sidecar_server(host, port, handler, tls_cert=tls_cert, tls_key=tls_key)
        except OSError as exc:
            # Name the address and the way out: a bare "[Errno 98]" strands
            # operators who double-clicked the menu entry while already
            # running. The raw strerror stays in the message for greppability.
            hint = (f"cannot serve on {host}:{port}: {exc.strerror or exc}. "
                    "Is another Vortex Terminal already running? Use --bind-port to choose a free port.")
            raise OSError(exc.errno, hint) from exc
        server.token = token
        tls_enabled = bool(server.tls_enabled)
        scheme = "https" if tls_enabled else "http"

        def stop_on_term(_signum: int, _frame: Any) -> None:
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, stop_on_term)
        signal.signal(signal.SIGHUP, stop_on_term)
        runtime_file = write_runtime_metadata(host, server.server_port, token, scheme=scheme, tls=tls_enabled)
        server.runtime_file = runtime_file
        try:
            store.append_audit("sidecar_started", {
                "host": host,
                "port": server.server_port,
                "scheme": scheme,
                "tls": tls_enabled,
                "allow_terminated_tls": bool(allow_terminated_tls),
                "auto_generated_token": auto_generated,
                "token_fingerprint": token_fingerprint(token),
            })
        except Exception as exc:
            sys.stderr.write(f"[vortex-sidecar] audit write failed for sidecar_started: {exc}\n")
        print(json.dumps({
            "backend": "online",
            "host": host,
            "port": server.server_port,
            "scheme": scheme,
            "tls": tls_enabled,
            "auth_required": True,
            "version": APP_VERSION,
        }), flush=True)
        if print_token:
            sys.stderr.write(f"[vortex-sidecar] capability token: {token}\n")
            sys.stderr.flush()
        elif auto_generated and sys.stderr.isatty():
            sys.stderr.write(
                f"[vortex-sidecar] generated capability token saved to {runtime_file.parent / RUNTIME_TOKEN_FILE} (0600)\n"
            )
            sys.stderr.flush()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        handler.executor.shutdown()
        try:
            handler.remote.shutdown()
        except Exception:
            pass
        handler.sessions.shutdown()
        try:
            _load("models.manager").shutdown()
        except Exception:
            pass
        if server is not None:
            server.server_close()
        remove_runtime_metadata(runtime_file)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Vortex Terminal local Linux sidecar")
    parser.add_argument("--host", default=os.environ.get("VORTEX_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("VORTEX_PORT", "8765")))
    parser.add_argument("--token", default=None, help="Explicit capability token (>=32 chars); prefer --token-stdin or auto-generation")
    parser.add_argument("--token-stdin", action="store_true", help="Read capability token from stdin (avoids exposing it in /proc/<pid>/environ)")
    parser.add_argument("--tls-cert", default=None, help="PEM TLS certificate file for HTTPS binds")
    parser.add_argument("--tls-key", default=None, help="Owner-only PEM TLS private key file for HTTPS binds")
    parser.add_argument("--allow-terminated-tls", action="store_true", help="Allow non-loopback plain HTTP only behind a trusted TLS-terminating proxy")
    parser.add_argument("--print-token", action="store_true", help="Print the active capability token to stderr on startup")
    parser.add_argument("--allow-frame-host", action="append", default=[],
                        help="Host that may embed the app in a browser frame (repeatable; '.example.com' suffix matching). Default: nothing may embed the app.")
    args = parser.parse_args()
    try:
        if args.token is not None and args.token_stdin:
            raise ValueError("use either --token or --token-stdin, not both")
        if args.token_stdin:
            chosen_token: str | None = read_sidecar_token_from_stdin()
        elif args.token is not None:
            chosen_token = args.token
        else:
            env_token = os.environ.get("VORTEX_SIDECAR_TOKEN")
            chosen_token = env_token if env_token is not None else None
        serve(
            args.host,
            args.port,
            chosen_token,
            frame_hosts=args.allow_frame_host or None,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
            allow_terminated_tls=bool(args.allow_terminated_tls),
            print_token=bool(args.print_token),
        )
    except (ValueError, OSError, PermissionError) as exc:
        parser.error(str(exc))
