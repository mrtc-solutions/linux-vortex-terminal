"""Registry of the orchestrated local models: state, validation, and history.

The registry records facts; it does not choose models. Installation and
loading are always read live from Ollama. Intended capabilities come from
``local_models``. Validated capabilities come only from recorded benchmarks,
and are tied to the model digest, so a re-pulled model must be benchmarked
again. Routing additionally requires explicit operator approval.
"""
from __future__ import annotations

import json
import platform
import sqlite3
import subprocess
import sys as _sys
import threading
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

for _alias in ("models.local_registry", "backend.models.local_registry"):
    _sys.modules.setdefault(_alias, _sys.modules[__name__])

try:
    from . import manager as _manager
    from .local_models import CAPABILITIES, LOCAL_MODELS, canonical_name
    from .ollama_client import GATE, OllamaClient, OllamaError
    from .router import hardware_profile
except ImportError:  # pragma: no cover - direct module import
    from models import manager as _manager  # type: ignore
    from models.local_models import CAPABILITIES, LOCAL_MODELS, canonical_name  # type: ignore
    from models.ollama_client import GATE, OllamaClient, OllamaError  # type: ignore
    from models.router import hardware_profile  # type: ignore

STATE_LABELS = {
    "registered": "Registered", "download_pending": "Download pending", "downloading": "Downloading",
    "installed": "Installed", "available": "Available", "loaded": "Loaded",
    "benchmark_pending": "Benchmark pending", "validated": "Validated",
    "approved": "Approved for routing", "disabled": "Disabled",
}
RUNTIME_OVERHEAD_MB = 300
_STORES: "weakref.WeakSet[Any]" = weakref.WeakSet()
_READY: "weakref.WeakSet[Any]" = weakref.WeakSet()
_SCHEMA_LOCK = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def client_for(settings: dict[str, Any]) -> OllamaClient:
    return OllamaClient(str(settings.get("ollama_endpoint") or "") or None)


def ensure_schema(store: Any) -> None:
    if store in _READY:
        return
    with _SCHEMA_LOCK, store.lock, store.connect() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS local_models (
                name TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,
                approved_digest TEXT, approved_at TEXT, verified_digest TEXT,
                details_json TEXT NOT NULL DEFAULT '{}', benchmark_digest TEXT, benchmarked_at TEXT,
                last_error TEXT, last_error_at TEXT, updated_at TEXT NOT NULL
            )""")
        db.execute(
            """CREATE TABLE IF NOT EXISTS local_model_benchmarks (
                name TEXT NOT NULL, capability TEXT NOT NULL, digest TEXT NOT NULL, suite TEXT NOT NULL,
                passed INTEGER NOT NULL, total INTEGER NOT NULL, validated INTEGER NOT NULL,
                metrics_json TEXT NOT NULL, cases_json TEXT NOT NULL, at TEXT NOT NULL,
                PRIMARY KEY (name, capability)
            )""")
        db.execute(
            """CREATE TABLE IF NOT EXISTS local_inference_runs (
                id TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT, source TEXT NOT NULL,
                conversation_id TEXT, task_id TEXT, requested_mode TEXT NOT NULL, mode TEXT, mode_reason TEXT,
                task_type TEXT, state TEXT NOT NULL, packet_digest TEXT, detail_json TEXT NOT NULL
            )""")
        db.execute(
            """CREATE TABLE IF NOT EXISTS local_inference_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, at TEXT NOT NULL, role TEXT NOT NULL,
                model TEXT NOT NULL, digest TEXT, state TEXT NOT NULL, attempt INTEGER NOT NULL,
                context_tokens INTEGER, metrics_json TEXT NOT NULL, memory_json TEXT NOT NULL,
                validation_json TEXT NOT NULL, error TEXT
            )""")
        db.execute("CREATE INDEX IF NOT EXISTS local_inference_steps_model ON local_inference_steps(model, id)")
        db.execute("CREATE INDEX IF NOT EXISTS local_inference_steps_run ON local_inference_steps(run_id)")
        db.execute("CREATE TABLE IF NOT EXISTS local_ai_sessions (conversation_id TEXT PRIMARY KEY, mode TEXT NOT NULL, updated_at TEXT NOT NULL)")
        for name in LOCAL_MODELS:
            db.execute("INSERT OR IGNORE INTO local_models(name, updated_at) VALUES (?,?)", (name, now_iso()))
    _STORES.add(store)
    _READY.add(store)
    _manager.add_job_listener(_record_job)


def _record_job(job: dict[str, Any]) -> None:
    """Persist how a download ended, also when no window was open to see it."""
    name = canonical_name(str(job.get("name") or ""))
    if not name or job.get("status") not in {"failed", "completed"}:
        return
    for store in list(_STORES):
        try:
            record_error(store, name, str(job.get("error") or "download failed") if job["status"] == "failed" else None)
        except (OSError, sqlite3.Error):
            continue


def require(name: str) -> str:
    found = canonical_name(name)
    if not found:
        raise ValueError("model is not in the local orchestrator registry")
    return found


def _update(store: Any, name: str, **fields: Any) -> None:
    ensure_schema(store)
    fields["updated_at"] = now_iso()
    columns = ", ".join(f"{key}=?" for key in fields)
    with store.lock, store.connect() as db:
        db.execute(f"UPDATE local_models SET {columns} WHERE name=?", (*fields.values(), name))


def record_error(store: Any, name: str, error: str | None) -> None:
    _update(store, name, last_error=str(error)[:300] if error else None, last_error_at=now_iso() if error else None)


def rows(store: Any) -> dict[str, dict[str, Any]]:
    ensure_schema(store)
    with store.connect() as db:
        models = {row["name"]: dict(row) for row in db.execute("SELECT * FROM local_models")}
        for row in db.execute("SELECT * FROM local_model_benchmarks"):
            if row["name"] in models:
                item = dict(row)
                item["metrics"] = json.loads(item.pop("metrics_json"))
                item["cases"] = json.loads(item.pop("cases_json"))
                models[row["name"]].setdefault("benchmarks", {})[row["capability"]] = item
    return {name: models[name] for name in LOCAL_MODELS if name in models}


def has_approved(store: Any, capabilities: tuple[str, ...] | None = None) -> bool:
    """Cheap check that never touches Ollama."""
    ensure_schema(store)
    with store.connect() as db:
        if capabilities:
            marks = ",".join("?" * len(capabilities))
            return db.execute(
                "SELECT 1 FROM local_models m JOIN local_model_benchmarks b ON b.name=m.name AND b.digest=m.approved_digest"
                f" WHERE m.enabled=1 AND b.validated=1 AND b.capability IN ({marks}) LIMIT 1", capabilities).fetchone() is not None
        return db.execute("SELECT 1 FROM local_models WHERE enabled=1 AND approved_digest IS NOT NULL LIMIT 1").fetchone() is not None


# ------------------------------------------------------------------- memory

def _kv_cache_mb(info: dict[str, Any], context: int) -> int:
    arch = str(info.get("general.architecture") or "")

    def number(key: str) -> int:
        value = info.get(f"{arch}.{key}")
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    layers, width, heads = number("block_count"), number("embedding_length"), number("attention.head_count")
    if not (layers and width and heads):
        return 256  # unknown shape: assume more than these small models need
    kv_heads = number("attention.head_count_kv") or heads
    key = number("attention.key_length") or width // heads
    value = number("attention.value_length") or width // heads
    return int(layers * context * kv_heads * (key + value) * 2 / 1024 ** 2)  # 16-bit cache


def memory_estimate(details: dict[str, Any], size_bytes: int | None, context: int) -> dict[str, Any]:
    """Inference memory, which is larger than the file on disk.

    A measured value from a real load is preferred over the estimate.
    """
    disk_mb = int((size_bytes or 0) / 1024 ** 2)
    estimate = disk_mb + _kv_cache_mb(details.get("model_info") or {}, context) + RUNTIME_OVERHEAD_MB if disk_mb else None
    measured = details.get("measured_memory_mb") if int(details.get("measured_context") or 0) >= context else None
    return {"disk_mb": disk_mb or None, "estimated_mb": estimate, "measured_mb": measured,
            "required_mb": measured or estimate, "basis": "measured" if measured else ("estimated" if estimate else "unknown")}


def record_memory(store: Any, name: str, measured_mb: int, context: int) -> None:
    measured_mb = max(0, int(measured_mb))
    context = max(0, int(context))
    with store.lock, store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT details_json FROM local_models WHERE name=?", (name,)).fetchone()
        if not row:
            return
        details = json.loads(row[0] or "{}")
        prev_mb = int(details.get("measured_memory_mb") or 0)
        prev_ctx = int(details.get("measured_context") or 0)
        by_ctx = details.get("measured_by_context") if isinstance(details.get("measured_by_context"), dict) else {}
        ctx_key = str(context)
        by_ctx[ctx_key] = max(int(by_ctx.get(ctx_key) or 0), measured_mb)
        details["measured_by_context"] = by_ctx
        details["measured_memory_mb"] = max(prev_mb, measured_mb)
        details["measured_context"] = max(prev_ctx, context)
        db.execute("UPDATE local_models SET details_json=?, updated_at=? WHERE name=?",
                   (json.dumps(details), now_iso(), name))


# ------------------------------------------------------------- live snapshot

def verify(store: Any, client: OllamaClient, name: str, digest: str) -> dict[str, Any]:
    """Confirm a listed model through ``/api/show`` and keep its metadata."""
    shown = client.show(name)
    info: dict[str, Any] = shown["model_info"] if isinstance(shown.get("model_info"), dict) else {}
    arch = str(info.get("general.architecture") or "")
    keep = ("block_count", "embedding_length", "attention.head_count", "attention.head_count_kv",
            "attention.key_length", "attention.value_length", "context_length")
    declared: dict[str, Any] = shown["details"] if isinstance(shown.get("details"), dict) else {}
    details = {
        "family": declared.get("family"), "parameter_size": declared.get("parameter_size"),
        "quantization": declared.get("quantization_level"), "format": declared.get("format"),
        "ollama_capabilities": [str(item)[:40] for item in shown.get("capabilities") or []][:12],
        "context_length": info.get(f"{arch}.context_length"),
        "model_info": {"general.architecture": arch, **{f"{arch}.{key}": info.get(f"{arch}.{key}") for key in keep}},
    }
    _update(store, name, verified_digest=digest, details_json=json.dumps(details), last_error=None, last_error_at=None)
    return details


def snapshot(store: Any, settings: dict[str, Any], *, client: OllamaClient | None = None) -> dict[str, Any]:
    """Merge the registry with what Ollama reports right now."""
    ensure_schema(store)
    runtime: dict[str, Any] = {"state": "healthy", "reason": None, "version": None}
    tags: dict[str, dict[str, Any]] = {}
    loaded: dict[str, dict[str, Any]] = {}
    other_loaded: list[str] = []
    try:
        client = client or client_for(settings)
        runtime.update({"endpoint": client.endpoint, "version": client.version()})
        for row in client.tags():
            found = canonical_name(row["name"])
            if found:
                tags[found] = row
        for row in client.ps():
            found = canonical_name(row["name"])
            if found:
                loaded[found] = row
            else:
                other_loaded.append(row["name"])
    except OllamaError as exc:
        runtime.update({"state": "blocked" if exc.kind == "blocked" else "unavailable", "reason": exc.detail})
        tags, loaded = {}, {}
    jobs = _manager.downloads()
    context = int(settings.get("local_ai_context_tokens") or 2048)
    models = []
    for name, row in rows(store).items():
        meta, tag = LOCAL_MODELS[name], tags.get(name)
        digest = str((tag or {}).get("digest") or "")
        details = json.loads(row.get("details_json") or "{}")
        available, error = False, row.get("last_error")
        if tag and client is not None:
            if digest and row.get("verified_digest") == digest:
                available = True
            else:
                try:
                    details, available, error = verify(store, client, name, digest), True, None
                except OllamaError as exc:
                    error = f"Installed, but Ollama could not open it: {exc.detail}"
                    record_error(store, name, error)
        benchmarks = row.get("benchmarks") or {}
        current = {key: item for key, item in benchmarks.items() if tag and digest and item["digest"] == digest}
        validated = [key for key in CAPABILITIES if (current.get(key) or {}).get("validated")]
        # Approval names one exact digest. An updated model must be re-approved.
        approved = bool(row["enabled"] and available and validated and row.get("approved_digest") == digest)
        job = jobs.get(name) or {}
        states = ["registered"]
        if job.get("status") == "queued":
            states.append("download_pending")
        elif job.get("status") in _manager._ACTIVE_JOB_STATES:
            states.append("downloading")
        if tag:
            states.append("installed")
        if available:
            states.append("available")
        if name in loaded:
            states.append("loaded")
        if available and not current:
            states.append("benchmark_pending")
        if validated:
            states.append("validated")
        if approved:
            states.append("approved")
        if not row["enabled"]:
            states.append("disabled")
        headline = states[-1]
        speeds = [item["metrics"].get("tokens_per_second") for item in current.values() if item["metrics"].get("tokens_per_second")]
        latencies = [item["metrics"].get("median_ms") for item in current.values() if item["metrics"].get("median_ms")]
        memory = memory_estimate(details, (tag or {}).get("size"), context)
        models.append({
            "name": name, "label": meta["label"], "purpose": meta["purpose"], "intended": list(meta["intended"]),
            "states": states, "state": headline, "state_label": STATE_LABELS[headline],
            "installed": bool(tag), "available": available, "loaded": name in loaded, "enabled": bool(row["enabled"]),
            "validated": validated, "approved": approved, "approval_stale": bool(row.get("approved_digest") and tag and row["approved_digest"] != digest),
            "digest": digest or None, "size_bytes": (tag or {}).get("size"), "download_estimate_gb": meta["disk_gb"],
            "details": {key: value for key, value in details.items() if key != "model_info"}, "memory": memory,
            "loaded_memory_mb": int(loaded[name].get("size") or 0) // 1024 ** 2 if name in loaded else None,
            "benchmarks": benchmarks, "benchmark_current": bool(current), "benchmarked_at": row.get("benchmarked_at"),
            "tokens_per_second": round(sum(speeds) / len(speeds), 2) if speeds else None,
            "median_latency_ms": int(sum(latencies) / len(latencies)) if latencies else None,
            "download": job or None, "error": error, "error_at": row.get("last_error_at"),
        })
    return {"ollama": runtime, "models": models, "other_loaded": other_loaded, "gate": GATE.snapshot(),
            "missing": [item["name"] for item in models if not item["installed"]] if runtime["state"] == "healthy" else None,
            "capabilities": CAPABILITIES, "state_labels": STATE_LABELS}


# --------------------------------------------------------- operator decisions

def set_enabled(store: Any, name: str, enabled: bool) -> None:
    _update(store, require(name), enabled=1 if enabled else 0)


def approve(store: Any, settings: dict[str, Any], name: str, approved: bool) -> None:
    """Approve one exact digest, and only after it passed a benchmark."""
    name = require(name)
    if not approved:
        _update(store, name, approved_digest=None, approved_at=None)
        return
    item = next(row for row in snapshot(store, settings)["models"] if row["name"] == name)
    if not item["available"]:
        raise ValueError("The model must be installed and verified through Ollama before it can be approved.")
    if not item["validated"]:
        raise ValueError("The model has no validated capability. Run its benchmark first; a model that fails cannot be approved.")
    if not item["enabled"]:
        raise ValueError("The model is disabled. Enable it before approving it.")
    _update(store, name, approved_digest=item["digest"], approved_at=now_iso())


def save_benchmark(store: Any, name: str, capability: str, digest: str, suite: str, passed: int, total: int,
                   validated: bool, metrics: dict[str, Any], cases: list[dict[str, Any]]) -> None:
    ensure_schema(store)
    with store.lock, store.connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO local_model_benchmarks(name, capability, digest, suite, passed, total, validated, metrics_json, cases_json, at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (name, capability, digest, suite, passed, total, int(validated), json.dumps(metrics), json.dumps(cases), now_iso()))
    _update(store, name, benchmark_digest=digest, benchmarked_at=now_iso())


# ------------------------------------------------------------- session mode

def session_mode(store: Any, conversation_id: str | None) -> str | None:
    if not conversation_id:
        return None
    ensure_schema(store)
    with store.connect() as db:
        row = db.execute("SELECT mode FROM local_ai_sessions WHERE conversation_id=?", (conversation_id,)).fetchone()
    return row["mode"] if row else None


def set_session_mode(store: Any, conversation_id: str, mode: str | None) -> None:
    if mode is not None and mode not in {"auto", "fast", "specialist", "council"}:
        raise ValueError("mode must be auto, fast, specialist, council, or null")
    ensure_schema(store)
    with store.lock, store.connect() as db:
        if mode is None:
            db.execute("DELETE FROM local_ai_sessions WHERE conversation_id=?", (conversation_id,))
        else:
            db.execute("INSERT OR REPLACE INTO local_ai_sessions(conversation_id, mode, updated_at) VALUES (?,?,?)",
                       (conversation_id, mode, now_iso()))


# -------------------------------------------------------------- environment

def _gpu() -> dict[str, Any]:
    vendors = {"0x10de": "NVIDIA", "0x1002": "AMD", "0x8086": "Intel"}
    cards: list[dict[str, Any]] = []
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]")):
        try:
            vendor = (card / "device/vendor").read_text().strip()
        except OSError:
            continue
        vram = None
        try:
            vram = int((card / "device/mem_info_vram_total").read_text()) // 1024 ** 2
        except (OSError, ValueError):
            pass
        cards.append({"vendor": vendors.get(vendor, vendor), "vram_mb": vram})
    # An integrated GPU is reported, but it does not make this a GPU host.
    usable = any(card["vendor"] == "NVIDIA" or (card["vendor"] == "AMD" and (card["vram_mb"] or 0) >= 2048) for card in cards)
    return {"cards": cards, "usable_for_inference": usable, "mode": "gpu-candidate" if usable else "cpu-only"}


def _service_state() -> str:
    try:
        proc = subprocess.run(["/usr/bin/systemctl", "is-active", "ollama"], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=2, check=False)
        return proc.stdout.strip()[:40] or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "systemd unavailable"


def environment() -> dict[str, Any]:
    release: dict[str, str] = {}
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        pass
    status = _manager.runtime_status()
    hardware = hardware_profile(str(_manager.data_root()))
    return {
        "distribution": release.get("PRETTY_NAME") or "unknown", "kernel": platform.release(),
        "architecture": hardware["architecture"], "cpu_cores": hardware["cpu_cores"],
        "ram_total_mb": hardware["ram_total_mb"], "ram_available_mb": hardware["ram_available_mb"],
        "disk_free_gb": status.get("disk_free_gb"), "gpu": _gpu(),
        "ollama": {"installed": status["installed"], "path": status["path"], "version": status["version"],
                   "service": _service_state(), "managed_server": status["server"]["state"],
                   "api_state": status["api_state"], "api_version": status["api_version"],
                   "api_reason": status["api_reason"], "endpoint": status["endpoint"],
                   "models": [item["name"] for item in status["models"]]},
    }
