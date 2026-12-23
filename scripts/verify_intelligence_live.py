#!/usr/bin/env python3
"""Live end-to-end validation of the evidence-grounded intelligence engine.

Run ONLY on a Linux installation that already has locally installed, approved
Ollama / GGUF / llamafile models. This script never downloads a model and never
fabricates inference output. If no approved model is present it reports the
blocking condition honestly and exits 2.

Usage:
    python3 scripts/verify_intelligence_live.py
    python3 scripts/verify_intelligence_live.py --report out/intelligence_live_report.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.config import load_settings  # noqa: E402
from backend.intelligence.engine import IntelligenceEngine  # noqa: E402
from backend.intelligence.evaluation import run_suite  # noqa: E402
from backend.intelligence.governance import approved_models  # noqa: E402
from backend.vortex_backend import ExecutionManager, Store  # noqa: E402
from backend.workspace import Workspace  # noqa: E402
from backend.orchestrate import finish_task, run_turn  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", default="out/intelligence_live_report.json")
    args = parser.parse_args()
    settings = load_settings()
    store = Store()
    governance = approved_models(settings, store=store)
    eligible = governance.get("eligible") or []
    print(f"[live] approved local models: {[m['model'] for m in eligible]}")
    print(f"[live] resource mode: {governance.get('resource_mode')}, policy: {governance.get('policy')}")
    if not eligible:
        print("[live] BLOCKED: no approved local models are installed. No real inference was performed.")
        print("[live] On your Linux host, start Ollama, then benchmark and approve an "
              "already-installed model in the Local AI window (nothing is downloaded here):")
        print("         ollama serve")
        print("         python3 scripts/benchmark_local_model.py <installed-model>")
        print("         # Local AI window -> Benchmark -> Approve (digest-bound operator decision)")
        print("         python3 scripts/verify_intelligence_live.py")
        return 2

    engine = IntelligenceEngine()
    workspace = Workspace(store)
    executor = ExecutionManager(store)
    executor.workspace = workspace
    outputs = []

    # 1. Deterministic arithmetic with genuine local inference.
    started = time.monotonic()
    calc = engine.analyse("Calculate 17 * 23 and state the result.", settings=settings, store=store)
    outputs.append({
        "case": "arithmetic",
        "objective": calc.objective,
        "models": [f"{a.provider}:{a.model} ({a.role}, {a.state}, unload={a.unload_state})" for a in calc.assessments],
        "outcome": calc.triangulation.outcome,
        "evidence_support": calc.triangulation.evidence_support,
        "checks": [c.to_dict() for c in calc.checks],
        "claims": [c.to_dict() for c in calc.claims],
        "answer": calc.synthesis.answer,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "peak_memory_kb": calc.peak_memory_kb,
    })

    # 2. Real observed evidence through the production planner/Guardian/execution path.
    turn = run_turn(store, workspace, executor, "whoami", cwd=str(ROOT),
                    engagement_id=None, conversation_id=None, settings=settings)
    op = turn.get("operation")
    if op:
        for _ in range(400):
            current = store.get_operation(op["id"])
            if current and current.get("status") not in {"started", "running"}:
                op = current
                break
            time.sleep(0.05)
        finish_task(workspace, turn["task"]["id"], op, turn["plan"], executor=executor, store=store)
        from backend.intelligence.storage import get_record_for_operation
        observed = get_record_for_operation(store, op["id"])
        if observed:
            outputs.append({
                "case": "observed_operation",
                "operation_id": op["id"],
                "models": [m["model"] for m in observed["models_consulted"]],
                "outcome": observed["triangulation"]["outcome"],
                "evidence_support": observed["triangulation"]["evidence_support"],
                "answer": observed["synthesis"]["answer"],
            })
    executor.shutdown()

    # 3. Versioned evaluation suite with real local models.
    suite = run_suite(mode="real_local_models", settings=settings, store=store)
    payload = {
        "mode": "real_local_models",
        "approved_models": [m["model"] for m in eligible],
        "approval_policy": "Only digest-benchmarked, operator-approved local models; no downloads or automatic approval.",
        "live_cases": outputs,
        "evaluation_suite": suite,
    }
    report = Path(args.report)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    print(f"[live] wrote {report}")
    print("[live] model quality:", suite["model_quality"]["status"], suite["model_quality"]["metrics"])
    print("[live] orchestration reliability:", suite["orchestration_reliability"]["metrics"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
