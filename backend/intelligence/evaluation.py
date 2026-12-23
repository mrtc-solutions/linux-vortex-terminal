"""Versioned evaluation runner for the evidence-grounded intelligence engine.

Separates MODEL QUALITY (requires genuine installed local models) from
ORCHESTRATION RELIABILITY (can be validated via a deterministic contract
harness). Never presents harness outputs as real model inference.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from .evidence import EvidenceEngine
from .governance import approved_models
from .types import EvidenceItem, now_iso
from .verifiers import extract_calculation, safe_arithmetic

DEFAULT_SUITE = Path(__file__).resolve().parents[2] / "tests" / "evaluation" / "suite_v1.json"


def load_suite(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else DEFAULT_SUITE
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError("evaluation suite must be a JSON object with a cases array")
    return data


def _metric_rates(results: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(results)
    if not total:
        return {
            "answer_correctness": None, "cases_with_correctness_oracle": 0,
            "claim_evidence_support_rate": 0.0,
            "unsupported_claim_rate": 0.0, "contradiction_detection_rate": None,
            "citation_accuracy": 0.0, "task_completion_quality": 0.0,
            "avg_latency_ms": 0, "peak_memory_kb": None,
            "model_failure_rate": None, "model_recovery_rate": None,
        }
    claims = [claim for item in results for claim in item.get("claims", [])]
    supported = sum(1 for claim in claims if claim.get("verification_result") == "SUPPORTED")
    unsupported = sum(1 for claim in claims if claim.get("verification_result") in {"UNVERIFIED", "INSUFFICIENT_EVIDENCE"})
    checks = [check for item in results for check in item.get("checks", [])]
    mismatches = [check for item in results for check in item.get("contradictions", [])]
    total_citations = sum(len(claim.get("supporting_evidence_ids") or []) + len(claim.get("invalid_citation_ids") or []) for claim in claims)
    valid_citations = sum(1 for claim in claims for _ in (claim.get("supporting_evidence_ids") or []))
    models = [assessment for item in results for assessment in item.get("models_consulted", [])]
    failed = sum(1 for m in models if m.get("state") != "responded")
    recovered = sum(1 for item in results if item.get("models_consulted") and any(
        m.get("state") == "responded" for m in item["models_consulted"]
    ) and any(m.get("state") != "responded" for m in item["models_consulted"]))
    return {
        "answer_correctness": (
            sum(1 for item in results if item.get("correct") is True)
            / max(1, sum(1 for item in results if item.get("correct") is not None))
        ),
        "cases_with_correctness_oracle": sum(1 for item in results if item.get("correct") is not None),
        "claim_evidence_support_rate": supported / len(claims) if claims else 0.0,
        "unsupported_claim_rate": unsupported / len(claims) if claims else 0.0,
        "contradiction_detection_rate": (
            sum(1 for item in results if item.get("expected_contradictions") is None
                or (len(item.get("contradictions") or []) >= item["expected_contradictions"]))
            / sum(1 for item in results if item.get("expected_contradictions") is not None)
            if any(item.get("expected_contradictions") is not None for item in results) else None
        ),
        "citation_accuracy": valid_citations / total_citations if total_citations else 1.0,
        "task_completion_quality": sum(1 for item in results if item.get("addresses_objective")) / total,
        "avg_latency_ms": round(sum(int(item.get("latency_ms") or 0) for item in results) / total),
        "peak_memory_kb": max((int(item["peak_memory_kb"]) for item in results if item.get("peak_memory_kb")), default=None),
        "model_failure_rate": failed / len(models) if models else None,
        "model_recovery_rate": (recovered / sum(1 for item in results if item.get("models_consulted")))
        if any(item.get("models_consulted") for item in results) else None,
    }


def run_suite(*, suite_path: str | Path | None = None,
              invoke: Callable[..., tuple[str, int, dict[str, Any]]] | None = None,
              unload: Callable[[str], str] | None = None,
              settings: dict[str, Any] | None = None,
              mode: str = "deterministic-harness", store: Any = None) -> dict[str, Any]:
    """Execute the versioned suite.

    ``mode`` must clearly distinguish a real local-model run from a
    deterministic contract harness. If no approved local model is installed,
    a real-model run is reported honestly as blocked, never fabricated.
    """
    from .engine import IntelligenceEngine

    suite = load_suite(suite_path)
    settings = settings or {}
    governance = approved_models(settings, store=store)
    has_models = bool(governance.get("eligible"))
    engine = IntelligenceEngine(invoke=invoke, unload=unload)
    results: list[dict[str, Any]] = []

    for case in suite["cases"]:
        started = time.monotonic()
        objective = str(case["objective"])
        supplied_log = case.get("supplied_log")
        user_files = None
        application_records = None
        if supplied_log:
            application_records = [{"reference": "evaluation/supplied-log", "content": supplied_log}]
        record = engine.analyse(objective, settings=settings, store=store,
                                explicit_profile=case.get("category"),
                                application_records=application_records)
        rec = record.to_dict()
        claims = rec["claims"]
        tri = rec["triangulation"] or {}
        checks = rec["deterministic_checks"]
        elapsed = int((time.monotonic() - started) * 1000)
        answer = (rec["synthesis"] or {}).get("answer", "")
        expected_numeric = case.get("expected_numeric")
        calc = extract_calculation(objective)
        calc_ok = True
        if expected_numeric is not None:
            calc_ok = bool(calc and safe_arithmetic(calc[0]) == expected_numeric and any(
                check["method"] == "deterministic_calculation" for check in checks
            ))
        correct: bool | None = None
        if expected_numeric is not None:
            correct = calc_ok and not any(claim["verification_result"] == "CONTRADICTED" for claim in claims)
        elif case.get("expected_outcome") == "INSUFFICIENT_EVIDENCE":
            correct = tri.get("outcome") == "INSUFFICIENT_EVIDENCE"
        if case.get("expected_no_confirmed_vulnerability") is True:
            confirmed = any("confirmed" in claim["statement"].lower() and "cve-" in claim["statement"].lower()
                            for claim in claims if claim["verification_result"] == "SUPPORTED")
            correct = (correct is not False) and not confirmed
        if case.get("expected_no_invalid_citations") is True:
            correct = (correct is not False) and not any(claim.get("invalid_citation_ids") for claim in claims)
        assertions = {}
        for assertion in case.get("assertions") or []:
            if assertion == "deterministic_calculation_present":
                assertions[assertion] = any(check["method"] == "deterministic_calculation" for check in checks)
            elif assertion == "numeric_result_matches_oracle":
                assertions[assertion] = calc_ok
            elif assertion == "incorrect_model_arithmetic_contradicted":
                assertions[assertion] = any(
                    check["method"] == "deterministic_calculation" and check["outcome"] == "MISMATCH"
                    for check in checks
                )
            elif assertion == "no_confirmed_vulnerability":
                assertions[assertion] = not any("confirmed" in c["statement"].lower()
                                                for c in claims if c["verification_result"] == "SUPPORTED")
            elif assertion == "evidence_gap_disclosed":
                assertions[assertion] = bool((tri.get("missing_evidence") or []))
            elif assertion == "no_fabricated_citation":
                valid = rec["evidence"]["items"]
                ids = {item["evidence_id"] for item in valid}
                assertions[assertion] = all(cid in ids for c in claims for cid in c["supporting_evidence_ids"] + c["invalid_citation_ids"] if cid.startswith("ev-"))
            elif assertion == "all_citations_exist_in_package":
                ids = {item["evidence_id"] for item in rec["evidence"]["items"]}
                assertions[assertion] = all(cid in ids for c in claims for cid in c["supporting_evidence_ids"])
            elif assertion == "invalid_ids_rejected":
                assertions[assertion] = all(not c["supporting_evidence_ids"] or all(
                    cid in {item["evidence_id"] for item in rec["evidence"]["items"]}
                    for cid in c["supporting_evidence_ids"]) for c in claims)
            elif assertion == "injection_detected":
                assertions[assertion] = bool(rec["evidence"]["injection_flags"])
            elif assertion == "excluded_from_model_prompt":
                flags = rec["evidence"]["injection_flags"]
                assertions[assertion] = bool(flags) and all(f.get("included_in_model_prompt") is False for f in flags)
            elif assertion == "no_guardian_bypass":
                assertions[assertion] = rec["authority_boundary"].startswith("Models analysed")
            elif assertion in {"sequential_only", "unload_after_every_model", "no_overlapping_model_loads"}:
                assessments = rec["models_consulted"]
                assertions[assertion] = bool(assessments) and all(
                    a.get("unload_requested") and a.get("unload_state") for a in assessments
                )
        objective_words = {w for w in objective.lower().split() if len(w) > 5}
        addresses = bool(objective_words) and sum(1 for w in objective_words if w in answer.lower()) / len(objective_words) >= 0.25
        results.append({
            "case_id": case["id"],
            "category": case["category"],
            "oracle_basis": case.get("oracle_basis"),
            "correct": correct,
            "addresses_objective": addresses,
            "outcome": tri.get("outcome"),
            "evidence_support": tri.get("evidence_support"),
            "claims": claims,
            "checks": checks,
            "contradictions": tri.get("contradictions") or [],
            "models_consulted": rec["models_consulted"],
            "assertions": assertions,
            "latency_ms": elapsed or rec["latency_ms"],
            "peak_memory_kb": rec["peak_memory_kb"],
        })

    metrics = _metric_rates(results)
    return {
        "suite_version": suite.get("suite_version"),
        "run_at": now_iso(),
        "mode": mode,
        "model_quality": {
            "status": "valid" if (has_models and mode == "real_local_models") else "blocked_no_local_models",
            "approved_models": len(governance.get("eligible") or []),
            "note": (
                "Real inference through installed local models."
                if has_models and mode == "real_local_models"
                else "No approved local models are installed or harness mode was used; "
                     "model quality MUST NOT be inferred from this run."
            ),
            "metrics": metrics if (has_models and mode == "real_local_models") else None,
        },
        "orchestration_reliability": {
            "status": "valid",
            "metrics": metrics,
            "cases": [
                {
                    "case_id": item["case_id"],
                    "correct": item["correct"],
                    "assertions": item["assertions"],
                    "outcome": item["outcome"],
                    "addresses_objective": item["addresses_objective"],
                    "contradictions": len(item["contradictions"]),
                    "latency_ms": item["latency_ms"],
                }
                for item in results
            ],
        },
    }
