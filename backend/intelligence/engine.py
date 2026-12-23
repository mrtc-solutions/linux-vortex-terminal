"""Top-level evidence-grounded intelligence pipeline.

    objective -> profile -> evidence package -> governance -> sequential
    model A (unload) -> model B (unload) -> deterministic checks ->
    conditional model C (unload) -> claim triangulation -> synthesis

Model output never affects planning, Guardian or execution authority.
"""
from __future__ import annotations

import hashlib
import resource
import time
from typing import Any, Callable

from .evidence import EvidenceEngine
from .governance import approved_models, can_run_sequential_model_evaluation
from .model_runner import assess_one, select_roster, should_call_adjudicator
from .profiles import select_profile
from .storage import save_record
from .synthesis import AnswerSynthesizer
from .triangulation import TriangulationEngine
from .types import Claim, EvidencePackage, VerificationRecord, now_iso
from .verifiers import DeterministicVerifier


def _peak_memory_kb() -> int | None:
    try:
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except Exception:
        return None


class IntelligenceEngine:
    def __init__(self, *, evidence_engine: EvidenceEngine | None = None,
                 invoke: Callable[..., tuple[str, int, dict[str, Any]]] | None = None,
                 unload: Callable[[str], str] | None = None) -> None:
        self.evidence_engine = evidence_engine or EvidenceEngine()
        self.invoke = invoke
        self.unload = unload

    def analyse(
        self,
        objective: str,
        *,
        settings: dict[str, Any] | None = None,
        explicit_profile: str | None = None,
        operation: dict[str, Any] | None = None,
        plan: dict[str, Any] | None = None,
        guardian: dict[str, Any] | None = None,
        conversation: dict[str, Any] | None = None,
        host_facts: dict[str, Any] | None = None,
        user_files: list[dict[str, Any]] | None = None,
        application_records: list[dict[str, Any]] | None = None,
        retrieved_documents: list[dict[str, Any]] | None = None,
        calculations: list[dict[str, Any]] | None = None,
        requires_verification: bool = False,
        store: Any = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        operation_id: str | None = None,
    ) -> VerificationRecord:
        started = time.monotonic()
        objective = str(objective or "").strip()[:8000]
        settings = settings or {}
        profile = select_profile(
            objective,
            explicit_profile=explicit_profile,
            has_operation_evidence=bool(operation and operation.get("commands")),
            requires_verification=requires_verification,
        )
        verifier = DeterministicVerifier(objective, EvidencePackage(objective=objective), profile)
        calc_items = list(calculations or [])
        authoritative = verifier.authoritative_calculation_evidence()
        if authoritative:
            calc_items.append(authoritative)

        package = self.evidence_engine.collect(
            objective,
            conversation=conversation,
            plan=plan,
            guardian=guardian,
            operation=operation,
            host_facts=host_facts,
            user_files=user_files,
            application_records=application_records,
            retrieved_documents=retrieved_documents,
            calculations=calc_items,
            settings=settings,
        )
        governance = approved_models(settings, store=store)
        record_id = "intel-" + hashlib.sha256(
            f"{now_iso()}|{objective}|{package.fingerprint}".encode("utf-8")
        ).hexdigest()[:16]
        record = VerificationRecord(
            record_id=record_id,
            objective=objective,
            profile=profile.profile_id,
            evidence_package=package,
            resource_mode="sequential",
            model_roster=[
                {k: v for k, v in item.items() if k != "roles"}
                for item in (governance.get("eligible") or [])
            ],
        )
        callable_invoke = self.invoke
        callable_unload = self.unload

        def deterministic_evidence_claims():
            """Direct observations from executed tools / deterministic code.

            These are labelled as originating from Vortex deterministic code,
            never from a model, and carry the real evidence ID as proof.
            """
            produced = []
            for item in package.items:
                if item.source_type not in {"tool_output", "deterministic_calculation"}:
                    continue
                if not item.included_in_model_prompt:
                    continue
                meta = item.execution_metadata
                if item.source_type == "tool_output":
                    display = str(meta.get("display") or item.source_reference)[:120]
                    exit_code = meta.get("exit_code")
                    out = " ".join(item.content.split())[:220]
                    statement = (
                        f"Observed command '{display}' exited with code {exit_code} "
                        f"and produced: {out}"
                    ) if exit_code is not None else f"Observed output for '{display}': {out}"
                    method = "system_diagnostic_comparison"
                else:
                    statement = item.content[:300]
                    method = "deterministic_calculation"
                claim = Claim(
                    claim_id="cl-ev-" + item.evidence_id[3:],
                    statement=statement,
                    category="OBSERVATION",
                    originating_model="vortex-deterministic",
                    role="deterministic_evidence",
                    supporting_evidence_ids=[item.evidence_id],
                    verification_method=method,
                    verification_result="SUPPORTED",
                    remaining_uncertainty="",
                    rationale="Directly recorded from observed execution or deterministic computation.",
                )
                produced.append(claim)
            return produced[:10]

        if not can_run_sequential_model_evaluation(governance):
            # No approved local model: deterministic evidence analysis only.
            record.claims = deterministic_evidence_claims()
            verifier = DeterministicVerifier(objective, package, profile)
            record.checks = verifier.run_checks(record.claims)
            record.triangulation = TriangulationEngine(objective, package, profile).triangulate(
                assessments=[], claims=record.claims, checks=record.checks,
            )
            record.synthesis = AnswerSynthesizer(objective, package).synthesize(record.claims, record.triangulation)
            record.synthesis.limitations.insert(
                0, "No approved local model was available; result is deterministic evidence analysis, "
                "not single-model or multi-model inference."
            )
            record.latency_ms = int((time.monotonic() - started) * 1000)
            record.peak_memory_kb = _peak_memory_kb()
            if store is not None:
                save_record(store, record, conversation_id=conversation_id, message_id=message_id, operation_id=operation_id)
            return record

        max_models = 1 if profile.profile_id == "creative" else min(profile.max_models, 3)
        # Model A and Model B must be distinct installed models where possible.
        roster = select_roster(governance, max_models=max_models)
        used: set[tuple[str, str]] = set()
        assessments = []
        claims = []

        def run_model(entry: dict[str, Any], role: str,
                      disputed: list[dict[str, Any]] | None = None) -> None:
            used.add((entry.get("provider"), entry.get("model")))
            assessment = assess_one(
                entry=entry, role=role, package=package, profile=profile, settings=settings,
                disputed_claims=disputed, invoke=callable_invoke, unload=callable_unload,
                store=store,
            )
            assessments.append(assessment)
            claims.extend(assessment.claims)

        if roster:
            run_model(roster[0], "primary")
        if len(roster) >= 2:
            # Same exact package; B's build_messages never receives A's answer.
            run_model(roster[1], "reviewer")
        else:
            # Only one approved model: never claim triangulation.
            pass

        # Preserve directly observed execution facts in the same ledger, clearly
        # attributed to deterministic code rather than to any model.
        claims = deterministic_evidence_claims() + claims
        verifier = DeterministicVerifier(objective, package, profile)
        checks = verifier.run_checks(claims)

        if len(roster) >= 2:
            need_c, reason = should_call_adjudicator(
                profile=profile, claims=claims, checks=checks,
                governance=governance, completed_models=2,
            )
            if need_c:
                third = select_roster(governance, max_models=1, exclude=used)
                if third:
                    disputed = [
                        c.to_dict() for c in claims
                        if c.verification_result in {"UNVERIFIED", "PARTIALLY_SUPPORTED", "CONTRADICTED",
                                                     "INSUFFICIENT_EVIDENCE"}
                    ][:10]
                    run_model(third[0], "adjudicator", disputed)
                    checks = verifier.run_checks(claims)

        record.assessments = assessments
        record.claims = claims
        record.checks = checks
        record.triangulation = TriangulationEngine(objective, package, profile).triangulate(
            assessments=assessments, claims=claims, checks=checks,
        )
        record.synthesis = AnswerSynthesizer(objective, package).synthesize(claims, record.triangulation)
        responded = [item for item in assessments if item.state == "responded"]
        if len(responded) <= 1:
            record.synthesis.limitations.insert(
                0, "Single-model analysis only; independent triangulation was not performed."
            )
        record.latency_ms = int((time.monotonic() - started) * 1000)
        record.peak_memory_kb = _peak_memory_kb()
        if store is not None:
            save_record(store, record, conversation_id=conversation_id, message_id=message_id, operation_id=operation_id)
        return record

