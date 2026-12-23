"""Native Linux Ollama client: loopback only, cancellable, bounded.

This is the single transport used by the local orchestrator. It covers
``/api/version``, ``tags``, ``ps``, ``show``, ``chat``, ``generate`` and
``pull``. A process-wide :data:`GATE` guarantees that at most one local
inference runs at a time; the older advisory and conversation paths take the
same gate, so a CPU-only 8 GB host is never asked to run two models at once.
"""
from __future__ import annotations

import http.client
import json
import re
import socket
import sys as _sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from typing import Any, Callable, Iterator

# One gate per process, whichever import layout loaded this module first.
for _alias in ("models.ollama_client", "backend.models.ollama_client"):
    _sys.modules.setdefault(_alias, _sys.modules[__name__])

DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_MAX_STATUS_BYTES = 8 * 1024 * 1024
_MAX_REQUEST_BYTES = 1024 * 1024
_MAX_LINE_BYTES = 1024 * 1024
_MAX_TEXT_CHARS = 64 * 1024


class OllamaError(RuntimeError):
    """``kind``: unavailable, timeout, cancelled, not_found, memory, busy,
    http_error, invalid_response, too_large, blocked, repetition."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


class InferenceGate:
    """One local inference at a time, re-entrant for the owning thread."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._owner: int | None = None
        self._depth = 0
        self._label = ""
        self._since = 0.0
        self._waiting = 0

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            return {"busy": self._owner is not None, "holder": self._label or None,
                    "held_seconds": round(time.monotonic() - self._since, 1) if self._owner is not None else 0,
                    "waiting": self._waiting}

    @contextmanager
    def slot(self, label: str, *, wait_seconds: float = 60.0,
             cancel: threading.Event | None = None) -> Iterator[None]:
        me = threading.get_ident()
        deadline = time.monotonic() + max(0.0, wait_seconds)
        with self._cond:
            if self._owner != me:
                self._waiting += 1
                try:
                    while self._owner is not None:
                        if cancel is not None and cancel.is_set():
                            raise OllamaError("cancelled", "Cancelled while waiting for the local model.")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise OllamaError("busy", f"Another local inference is running ({self._label}). Only one runs at a time.")
                        self._cond.wait(min(remaining, 0.25))
                    self._owner, self._label, self._since = me, label, time.monotonic()
                finally:
                    self._waiting -= 1
            self._depth += 1
        try:
            yield
        finally:
            with self._cond:
                self._depth -= 1
                if self._depth == 0:
                    self._owner, self._label = None, ""
                    self._cond.notify_all()


GATE = InferenceGate()


def _ms(value: Any) -> int | None:
    return int(value / 1e6) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def metrics(final: dict[str, Any], wall_ms: int, first_token_ms: int | None = None) -> dict[str, Any]:
    """Normalise Ollama's nanosecond counters. Missing counters stay ``None``."""
    count, duration = final.get("eval_count"), final.get("eval_duration")
    speed = None
    if isinstance(count, int) and isinstance(duration, int) and duration > 0:
        speed = round(count / (duration / 1e9), 2)
    return {
        "wall_ms": wall_ms, "first_token_ms": first_token_ms,
        "total_ms": _ms(final.get("total_duration")), "load_ms": _ms(final.get("load_duration")),
        "prompt_tokens": final.get("prompt_eval_count"), "prompt_ms": _ms(final.get("prompt_eval_duration")),
        "output_tokens": count, "output_ms": _ms(duration), "tokens_per_second": speed,
    }


class OllamaClient:
    def __init__(self, endpoint: str | None = None) -> None:
        raw = str(endpoint or DEFAULT_ENDPOINT).strip()
        if any(ch in raw for ch in ("\r", "\n", "\x00")):
            raise OllamaError("blocked", "The Ollama endpoint must be a loopback http address.")
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port or 11434
        except ValueError as exc:
            raise OllamaError("blocked", "The Ollama endpoint has an invalid port.") from exc
        if (
            parsed.scheme != "http"
            or host not in _LOOPBACK
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or not (1 <= port <= 65535)
        ):
            raise OllamaError("blocked", "The Ollama endpoint must be a loopback http address.")
        self.host, self.port = host, port
        self.endpoint = f"http://{'[' + host + ']' if ':' in host else host}:{self.port}"

    # ---------------------------------------------------------- transport
    def _records(self, method: str, path: str, body: dict[str, Any] | None = None, *,
                 connect_timeout: float = 5.0, idle_timeout: float | None = None,
                 deadline: float | None = None, cancel: threading.Event | None = None) -> Iterator[dict[str, Any]]:
        """Yield each JSON object of a (streamed or single) response.

        A watchdog closes the socket on cancel or deadline, so even a read
        blocked on a cold model load ends promptly. Ollama stops generating
        when its client disconnects.
        """
        payload = json.dumps(body).encode() if body is not None else None
        if payload is not None and len(payload) > _MAX_REQUEST_BYTES:
            raise OllamaError("too_large", "The request exceeds the local model payload limit.")
        # http.client never consults proxy variables: loopback stays loopback.
        conn = http.client.HTTPConnection(self.host, self.port, timeout=connect_timeout)
        reason: list[str] = []
        finished = threading.Event()
        try:
            conn.connect()
            sock = conn.sock
            sock.settimeout(idle_timeout)

            def watch() -> None:
                while not finished.wait(0.1):
                    if cancel is not None and cancel.is_set():
                        reason.append("cancelled")
                    elif deadline is not None and time.monotonic() >= deadline:
                        reason.append("timeout")
                    else:
                        continue
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return

            if cancel is not None or deadline is not None:
                threading.Thread(target=watch, name="vortex-ollama-watch", daemon=True).start()
            conn.request(method, path, body=payload, headers={"Content-Type": "application/json", "User-Agent": "Vortex/0.3"})
            response = conn.getresponse()
            if response.status >= 400:
                raw = response.read(65536).decode("utf-8", "replace")
                try:
                    message = str(json.loads(raw).get("error") or raw)
                except (ValueError, AttributeError):
                    message = raw
                raise self._error(response.status, message)
            if response.headers.get("Content-Type", "").startswith("application/x-ndjson"):
                while True:
                    line = response.readline(_MAX_LINE_BYTES + 1)
                    if not line:
                        break
                    if len(line) > _MAX_LINE_BYTES:
                        raise OllamaError("too_large", "Ollama sent an oversized stream record.")
                    if line.strip():
                        yield self._decode(line)
            else:
                raw_body = response.read(_MAX_STATUS_BYTES + 1)
                if len(raw_body) > _MAX_STATUS_BYTES:
                    raise OllamaError("too_large", "The Ollama response exceeds the allowed size.")
                yield self._decode(raw_body or b"{}")
            if reason:
                raise OSError("closed by watchdog")
        except OllamaError:
            if reason:
                raise self._stopped(reason[0]) from None
            raise
        except (OSError, http.client.HTTPException) as exc:
            if reason:
                raise self._stopped(reason[0]) from None
            if isinstance(exc, TimeoutError):
                raise OllamaError("timeout", "Ollama did not answer in time.") from exc
            raise OllamaError("unavailable", f"Ollama is not reachable at {self.endpoint}: {str(exc)[:160] or type(exc).__name__}") from exc
        finally:
            finished.set()
            conn.close()

    @staticmethod
    def _stopped(kind: str) -> OllamaError:
        return OllamaError(kind, "Cancelled by the operator." if kind == "cancelled" else "The local model exceeded its time limit.")

    @staticmethod
    def _decode(raw: bytes) -> dict[str, Any]:
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise OllamaError("invalid_response", "Ollama returned malformed JSON.") from exc
        if not isinstance(value, dict):
            raise OllamaError("invalid_response", "Ollama returned an unexpected JSON shape.")
        if value.get("error"):
            raise OllamaClient._error(500, str(value["error"]))
        return value

    @staticmethod
    def _error(status: int, message: str) -> OllamaError:
        lowered = message.lower()
        if status == 404 or re.search(r"\bmodel\b.{0,200}\bnot found\b", lowered):  # not "llama-server binary not found"
            kind = "not_found"
        elif "repeat limit" in lowered:  # Ollama stopped a model that was looping
            kind = "repetition"
        elif "memory" in lowered:
            kind = "memory"
        else:
            kind = "http_error"
        return OllamaError(kind, message.strip()[:300] or f"HTTP {status}")

    def _one(self, method: str, path: str, body: dict[str, Any] | None = None, *, timeout: float = 5.0) -> dict[str, Any]:
        for record in self._records(method, path, body, connect_timeout=min(timeout, 5.0), deadline=time.monotonic() + timeout):
            return record
        raise OllamaError("invalid_response", "Ollama returned an empty response.")

    # ------------------------------------------------------------- status
    def version(self, timeout: float = 2.0) -> str:
        return str(self._one("GET", "/api/version", timeout=timeout).get("version") or "")[:80]

    def tags(self, timeout: float = 3.0) -> list[dict[str, Any]]:
        rows = self._one("GET", "/api/tags", timeout=timeout).get("models")
        return [row for row in rows or [] if isinstance(row, dict) and isinstance(row.get("name"), str)]

    def ps(self, timeout: float = 3.0) -> list[dict[str, Any]]:
        rows = self._one("GET", "/api/ps", timeout=timeout).get("models")
        return [row for row in rows or [] if isinstance(row, dict) and isinstance(row.get("name"), str)]

    def show(self, model: str, timeout: float = 10.0) -> dict[str, Any]:
        return self._one("POST", "/api/show", {"model": model}, timeout=timeout)

    # ---------------------------------------------------------- inference
    def _infer(self, path: str, body: dict[str, Any], *, stream: bool, timeout: float,
               cancel: threading.Event | None, on_token: Callable[[str], None] | None) -> dict[str, Any]:
        body = {key: value for key, value in body.items() if value is not None}
        body["stream"] = bool(stream)
        with GATE.slot(str(body.get("model")), wait_seconds=timeout, cancel=cancel):
            # Waiting for another inference is not this model's latency or timeout.
            begun = time.monotonic()
            parts: list[str] = []
            size = 0
            first: int | None = None
            final: dict[str, Any] = {}
            for record in self._records("POST", path, body, deadline=begun + timeout, cancel=cancel):
                message = record.get("message")
                text = message.get("content") if isinstance(message, dict) else record.get("response")
                if isinstance(text, str) and text:
                    if first is None and stream:
                        first = int((time.monotonic() - begun) * 1000)
                    size += len(text)
                    if size > _MAX_TEXT_CHARS:
                        raise OllamaError("too_large", "The local model reply exceeded the allowed size.")
                    parts.append(text)
                    if on_token is not None:
                        on_token(text)
                if record.get("done"):
                    final = record
            wall_ms = int((time.monotonic() - begun) * 1000)
        if not final:
            raise OllamaError("invalid_response", "The Ollama response ended before it was complete.")
        return {"model": final.get("model") or body.get("model"), "text": "".join(parts),
                "done_reason": final.get("done_reason"), "streamed": bool(stream),
                "metrics": metrics(final, wall_ms, first)}

    def chat(self, model: str, messages: list[dict[str, str]], *, stream: bool = True, format: Any = None,
             options: dict[str, Any] | None = None, keep_alive: Any = None, think: bool | None = None,
             timeout: float = 180.0, cancel: threading.Event | None = None,
             on_token: Callable[[str], None] | None = None) -> dict[str, Any]:
        return self._infer("/api/chat", {"model": model, "messages": messages, "format": format, "options": options,
                                         "keep_alive": keep_alive, "think": think},
                           stream=stream, timeout=timeout, cancel=cancel, on_token=on_token)

    def generate(self, model: str, prompt: str, *, stream: bool = True, format: Any = None, system: str | None = None,
                 options: dict[str, Any] | None = None, keep_alive: Any = None, think: bool | None = None,
                 timeout: float = 180.0, cancel: threading.Event | None = None,
                 on_token: Callable[[str], None] | None = None) -> dict[str, Any]:
        return self._infer("/api/generate", {"model": model, "prompt": prompt, "system": system, "format": format,
                                             "options": options, "keep_alive": keep_alive, "think": think},
                           stream=stream, timeout=timeout, cancel=cancel, on_token=on_token)

    def load(self, model: str, *, keep_alive: Any = "15m", options: dict[str, Any] | None = None,
             timeout: float = 180.0, cancel: threading.Event | None = None) -> dict[str, Any]:
        """Load without generating (documented empty-prompt idiom)."""
        return self.generate(model, "", stream=False, options=options, keep_alive=keep_alive, timeout=timeout, cancel=cancel)

    def unload(self, model: str, *, timeout: float = 30.0) -> bool:
        """Ask Ollama to release ``model`` and confirm that it is gone."""
        deadline = time.monotonic() + timeout
        self.generate(model, "", stream=False, keep_alive=0, timeout=timeout)
        while time.monotonic() < deadline:
            if not any(row["name"].lower() == model.lower() for row in self.ps()):
                return True
            time.sleep(0.1)
        return False

    # ----------------------------------------------------------- download
    def pull(self, model: str, *, on_progress: Callable[[dict[str, Any]], None],
             cancel: threading.Event | None = None, idle_timeout: float = 180.0,
             max_duration: float = 1800.0, max_records: int = 50000) -> bool:
        success = False
        count = 0
        deadline = time.monotonic() + max(1.0, float(max_duration))
        for record in self._records("POST", "/api/pull", {"model": model, "stream": True},
                                    idle_timeout=idle_timeout, deadline=deadline, cancel=cancel):
            count += 1
            if count > max_records:
                raise OllamaError("too_large", "Ollama sent too many pull progress records.")
            on_progress(record)
            success = success or record.get("status") == "success"
        return success
