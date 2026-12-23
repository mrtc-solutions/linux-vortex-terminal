"""Evidence-grounded triangulation and disagreement resolution.

Core rule: evidence and deterministic checks decide; model consensus never
does. A single authoritative observation outweighs agreement between several
models. Unresolved disagreements are explained rather than arbitrated by vote.
"""
from __future__ import annotations

import re
from typing import Any

from .types import (
    TRIANGULATION_OUTCOMES,
    Claim,
    DeterministicCheck,
    EvidenceItem,
    EvidencePackage,
    ModelAssessment,
    TriangulationResult,
)

_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_])(\d+(?:\.\d+)?)(?![A-Za-z0-9_])")
_TOPIC_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "what", "which", "when", "where", "why", "how", "does", "did", "please",
    "about", "into", "have", "has", "been", "will", "would", "should", "could",
}


def _tokens(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9_.-]{2,}", str(text or "").lower())
            if word not in _TOPIC_STOPWORDS}


def _evidence_rank(item: EvidenceItem) -> int:
    """Higher rank wins. Authoritative deterministic/observed evidence outranks text."""
    if item.trust_level == "authoritative":
        return 5
    if item.source_type in {"tool_output", "os_observation"} and item.trust_level == "observed":
        return 4
    if item.source_type == "application_record" and item.trust_level == "observed":
        return 3
    if item.trust_level == "documented":
        return 2
    return 1


class TriangulationEngine:
    def __init__(self, objective: str, package: EvidencePackage, profile: Any) -> None:
        self.objective = str(objective or "")
        self.package = package
        self.profile = profile

    @staticmethod
    def _claims_disagree(left: Claim, right: Claim) -> dict[str, Any] | None:
        if left.category in {"RECOMMENDATION", "UNKNOWN"} or right.category in {"RECOMMENDATION", "UNKNOWN"}:
            return None
        left_tokens, right_tokens = _tokens(left.statement), _tokens(right.statement)
        a, b = left_tokens, right_tokens
        overlap = len(a & b) / max(1, min(len(a), len(b)))
        if overlap < 0.35:
            return None
        if left.numerical_value is not None and right.numerical_value is not None:
            if abs(left.numerical_value - right.numerical_value) > max(1e-6, abs(left.numerical_value) * 1e-6):
                return {
                    "kind": "numeric_disagreement",
                    "left": left.statement,
                    "right": right.statement,
                    "left_model": left.originating_model,
                    "right_model": right.originating_model,
                    "left_value": left.numerical_value,
                    "right_value": right.numerical_value,
                    "left_claim_id": left.claim_id,
                    "right_claim_id": right.claim_id,
                }
        negation = re.compile(r"\b(?:is not|are not|did not|no|failed|cannot|false)\b", re.I)
        antonyms = (
            ("running", "stopped"), ("open", "closed"), ("enabled", "disabled"),
            ("present", "absent"), ("active", "inactive"), ("succeeded", "failed"),
            ("healthy", "unhealthy"), ("patched", "unpatched"), ("vulnerable", "safe"),
            ("reachable", "unreachable"), ("encrypted", "unencrypted"),
        )
        left_neg = bool(negation.search(left.statement))
        right_neg = bool(negation.search(right.statement))
        opposite = any(
            (first in left_tokens and second in right_tokens)
            or (second in left_tokens and first in right_tokens)
            for first, second in antonyms
        )
        if (left_neg != right_neg or opposite) and overlap >= 0.55:
            return {
                "kind": "polarity_disagreement",
                "left": left.statement,
                "right": right.statement,
                "left_model": left.originating_model,
                "right_model": right.originating_model,
                "left_claim_id": left.claim_id,
                "right_claim_id": right.claim_id,
            }
        return None

    def _resolve_claim(self, claim: Claim, checks: list[DeterministicCheck]) -> tuple[str, str, str]:
        """Return (verification_result, method, rationale)."""
        claim_checks = [
            check for check in checks
            if check.target == claim.claim_id or claim.claim_id in check.expected or claim.claim_id in check.observed
        ]
        mismatches = [check for check in claim_checks if check.outcome == "MISMATCH"]
        matches = [check for check in claim_checks if check.outcome == "MATCH"]
        inconclusive = [check for check in claim_checks if check.outcome == "INCONCLUSIVE"]

        if claim.invalid_citation_ids:
            return (
                "UNVERIFIED", "citation_existence",
                "Claim cited evidence ID(s) not present in the supplied package: "
                + ", ".join(claim.invalid_citation_ids[:4]),
            )
        if mismatches:
            primary = next((check for check in mismatches if check.method == "deterministic_calculation"), mismatches[0])
            claim.contradicting_evidence_ids = list(dict.fromkeys(
                claim.contradicting_evidence_ids + primary.contradicting_evidence_ids
            ))
            claim.deterministic_check_ids.append(primary.check_id)
            claim.verification_method = primary.method
            claim.remaining_uncertainty = primary.details or "Deterministic check contradicted this claim."
            return "CONTRADICTED", primary.method, claim.remaining_uncertainty

        supporting = [self.package.by_id(cid) for cid in claim.supporting_evidence_ids]
        supporting = [item for item in supporting if item is not None and item.included_in_model_prompt]
        contradicting = [self.package.by_id(cid) for cid in claim.contradicting_evidence_ids]
        contradicting = [item for item in contradicting if item is not None]
        if contradicting and max(_evidence_rank(item) for item in contradicting) >= max(
            [_evidence_rank(item) for item in supporting] or [0]
        ):
            claim.verification_method = "evidence_exact_match"
            claim.remaining_uncertainty = "Contradicted by " + ", ".join(item.evidence_id for item in contradicting[:3])
            return "CONTRADICTED", "evidence_exact_match", claim.remaining_uncertainty

        if claim.category == "ASSUMPTION":
            claim.verification_method = "none"
            claim.verification_result = "UNVERIFIED"
            claim.remaining_uncertainty = "Stated as an assumption; not established by supplied evidence."
            return "UNVERIFIED", "none", claim.remaining_uncertainty
        if claim.category == "UNKNOWN":
            claim.verification_method = "none"
            claim.verification_result = "INSUFFICIENT_EVIDENCE"
            claim.remaining_uncertainty = "Explicitly identified as unknown; no establishing evidence supplied."
            return "INSUFFICIENT_EVIDENCE", "none", claim.remaining_uncertainty
        if claim.category == "RECOMMENDATION":
            # A recommendation may be grounded, but is never a verified fact.
            if supporting or matches:
                claim.verification_method = "evidence_substring"
                claim.verification_result = "PARTIALLY_SUPPORTED"
                claim.remaining_uncertainty = "Recommended action grounded in cited evidence; outcome not observed."
                return "PARTIALLY_SUPPORTED", "evidence_substring", claim.remaining_uncertainty
            claim.verification_method = "none"
            claim.verification_result = "UNVERIFIED"
            claim.remaining_uncertainty = "Recommendation without cited supporting evidence."
            return "UNVERIFIED", "none", claim.remaining_uncertainty

        if not supporting and not matches:
            claim.verification_method = "none"
            claim.verification_result = "INSUFFICIENT_EVIDENCE" if not contradicting else "CONTRADICTED"
            claim.remaining_uncertainty = "No supporting evidence ID supplied or found for this claim."
            return claim.verification_result, "none", claim.remaining_uncertainty

        direct = next((check for check in matches if check.method in {
            "evidence_exact_match", "deterministic_calculation", "structured_data_validation",
            "programming_validation", "citation_existence",
            "system_diagnostic_comparison", "security_result_comparison",
        }), None)
        if direct or (supporting and not inconclusive and not any(
            check.outcome == "INCONCLUSIVE" for check in claim_checks
        )):
            method = (direct.method if direct else "evidence_substring")
            claim.verification_method = method
            claim.verification_result = "SUPPORTED"
            claim.remaining_uncertainty = ""
            return "SUPPORTED", method, "Grounded in " + ", ".join(
                item.evidence_id for item in supporting[:3]
            ) + (" and deterministic check" if direct else "")

        claim.verification_method = "semantic_evidence_review"
        claim.verification_result = "PARTIALLY_SUPPORTED"
        claim.remaining_uncertainty = "Partial alignment with cited evidence; not fully established."
        return "PARTIALLY_SUPPORTED", "semantic_evidence_review", claim.remaining_uncertainty

    @staticmethod
    def _evidence_support(statuses: list[str], claims: list[Claim]) -> str:
        factual = [item for item in claims if item.category not in {"RECOMMENDATION", "UNKNOWN", "ASSUMPTION"}]
        if any(status == "CONTRADICTED" for status in statuses):
            return "Contradicted"
        if not factual or all(status in {"UNVERIFIED", "INSUFFICIENT_EVIDENCE", "OUT_OF_SCOPE"} for status in statuses):
            return "Unverified"
        supported = sum(1 for claim in factual if claim.verification_result == "SUPPORTED")
        partial = sum(1 for claim in factual if claim.verification_result == "PARTIALLY_SUPPORTED")
        if any(
            claim.verification_result in {"UNVERIFIED", "INSUFFICIENT_EVIDENCE"}
            for claim in factual
        ):
            # An unverified factual claim cannot be averaged away by verified
            # claims; qualitative evidence support only, never a numeric score.
            if supported or partial:
                return "Limited evidence support"
            return "Unverified"
        if supported == len(factual):
            return "High evidence support"
        if supported + partial >= len(factual) * 0.5:
            return "Moderate evidence support"
        return "Limited evidence support"

    def triangulate(self, *, assessments: list[ModelAssessment], claims: list[Claim],
                    checks: list[DeterministicCheck]) -> TriangulationResult:
        responded = [item for item in assessments if item.state == "responded"]
        result = TriangulationResult(outcome="INSUFFICIENT_EVIDENCE", evidence_support="Unable to determine")

        # Apply deterministic checks and claim verification status.
        verdicts: list[dict[str, Any]] = []
        for claim in claims:
            # Out-of-scope check: no topical overlap with the original objective.
            objective_tokens = _tokens(self.objective)
            claim_tokens = _tokens(claim.statement)
            corpus_tokens = set()
            for evidence_item in self.package.items:
                corpus_tokens |= _tokens(evidence_item.content)
            in_scope = bool(
                (objective_tokens & claim_tokens)
                or (corpus_tokens & claim_tokens)
                or claim.supporting_evidence_ids
                or claim.contradicting_evidence_ids
                or claim.numerical_value is not None
                or any(check.target == claim.claim_id for check in checks)
            )
            if objective_tokens and claim_tokens and not in_scope:
                claim.verification_result = "OUT_OF_SCOPE"
                claim.verification_method = "none"
                claim.remaining_uncertainty = "Not related to the original objective."
                status, method, rationale = claim.verification_result, claim.verification_method, claim.remaining_uncertainty
            else:
                status, method, rationale = self._resolve_claim(claim, checks)
                claim.verification_result = status
                claim.verification_method = method
                claim.remaining_uncertainty = rationale
            verdicts.append({
                "claim_id": claim.claim_id,
                "statement": claim.statement,
                "category": claim.category,
                "originating_model": claim.originating_model,
                "verification_result": status,
                "verification_method": method,
                "supporting_evidence_ids": claim.supporting_evidence_ids,
                "contradicting_evidence_ids": claim.contradicting_evidence_ids,
                "invalid_citation_ids": claim.invalid_citation_ids,
                "deterministic_check_ids": claim.deterministic_check_ids,
                "remaining_uncertainty": rationale,
            })
        result.claim_verdicts = verdicts
        statuses = [claim.verification_result for claim in claims]
        result.evidence_support = self._evidence_support(statuses, claims)

        # Contradictions between independent models' claims.
        disagreements: list[dict[str, Any]] = []
        by_model: dict[str, list[Claim]] = {}
        for claim in claims:
            by_model.setdefault(claim.originating_model, []).append(claim)
        model_keys = list(by_model)
        for i, first in enumerate(model_keys):
            for second in model_keys[i + 1:]:
                for left in by_model[first]:
                    for right in by_model[second]:
                        found = self._claims_disagree(left, right)
                        if found:
                            disagreements.append(found)

        # Evidence/deterministic contradictions.
        contradictions = [
            {
                "kind": "deterministic_mismatch",
                "check_id": check.check_id,
                "method": check.method,
                "target": check.target,
                "expected": check.expected,
                "observed": check.observed,
                "details": check.details,
                "contradicting_evidence_ids": check.contradicting_evidence_ids,
            }
            for check in checks if check.outcome == "MISMATCH"
        ]
        result.contradictions = contradictions[:20]

        # Resolve each disagreement strictly by evidence / deterministic checks.
        resolved: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []
        for item in disagreements[:20]:
            left_claim = next((c for c in claims if c.claim_id == item.get("left_claim_id")), None)
            right_claim = next((c for c in claims if c.claim_id == item.get("right_claim_id")), None)
            left_status = left_claim.verification_result if left_claim else "UNVERIFIED"
            right_status = right_claim.verification_result if right_claim else "UNVERIFIED"
            disputed_ids = {
                claim.claim_id for claim in (left_claim, right_claim) if claim
            }
            decisive = any(
                check.outcome == "MISMATCH" and check.method in {
                    "deterministic_calculation", "system_diagnostic_comparison", "security_result_comparison",
                } and check.target in disputed_ids
                for check in checks
            ) or any(
                claim.verification_result in {"SUPPORTED", "CONTRADICTED"}
                for claim in (left_claim, right_claim) if claim
            )
            item["left_status"] = left_status
            item["right_status"] = right_status
            winner = next(
                (claim for claim in (left_claim, right_claim)
                 if claim and claim.verification_result == "SUPPORTED"),
                None,
            )
            # Only an evidence-supported claim may win, and only when the rival
            # was actually contradicted. Never promote a contradicted claim.
            if decisive and winner is not None and "CONTRADICTED" in {left_status, right_status}:
                item["resolution"] = (
                    f"Resolved by evidence/deterministic check in favour of: {winner.statement[:200]}"
                )
                item["resolved_by"] = "evidence_or_deterministic_check"
                resolved.append(item)
            else:
                item["resolution"] = "Unresolved: no authoritative evidence distinguishes these claims."
                item["resolved_by"] = "none"
                unresolved.append(item)

        # Missing evidence: explicit model disclosures plus profile expectations.
        gaps: list[str] = []
        for assessment in responded:
            for gap in (assessment.structured.get("missing_evidence") or []):
                if isinstance(gap, str) and gap.strip() and gap[:240] not in gaps:
                    gaps.append(gap.strip()[:240])
            unknowns = assessment.structured.get("unknowns") or assessment.structured.get("uncertainties")
            if isinstance(unknowns, str) and unknowns.strip() and unknowns[:240] not in gaps:
                gaps.append(unknowns.strip()[:240])
        substantive = [item for item in self.package.items
                       if item.source_type in {"tool_output", "deterministic_calculation",
                                               "user_file", "security_assessment", "log", "retrieved_document"}]
        if not substantive:
            gaps.append("No observed tool output, document, calculation or assessment record was available for this objective.")
        if responded and not claims:
            gaps.append("Models produced no extractable claims; no conclusion could be verified.")
        if any(flag.get("included_in_model_prompt") is False for flag in self.package.injection_flags):
            gaps.append("One or more evidence items were excluded from model context due to suspected embedded instructions.")
        if "INSUFFICIENT_EVIDENCE" in statuses:
            gaps.append("Some claims could not be evaluated because supporting evidence was not supplied.")
        result.missing_evidence = gaps[:12]

        model_agreement = "none"
        if len(responded) >= 2:
            overlapping = len(disagreements)
            model_agreement = "disagreement" if overlapping or unresolved else "alignment"

        # Final outcome — never decided by vote count.
        if not responded:
            result.outcome = "INSUFFICIENT_EVIDENCE"
            result.reasoning = (
                "No approved local model completed an assessment; deterministic evidence analysis "
                "only. Vortex does not claim model triangulation."
            )
        elif len(responded) <= 1:
            result.outcome = "SINGLE_MODEL_ANALYSIS"
            result.reasoning = (
                "Only one approved local model completed the assessment; Vortex does not claim "
                "independent triangulation."
            )
        elif not claims:
            result.outcome = "INSUFFICIENT_EVIDENCE"
            result.reasoning = "No extractable claims or observed evidence support a reliable conclusion."
        elif unresolved:
            result.outcome = "DISAGREEMENT_UNRESOLVED"
            result.reasoning = (
                f"{len(unresolved)} material disagreement(s) could not be resolved by available "
                "evidence or deterministic checks; no arbitrary winner is selected."
            )
        elif resolved or any(
            item.get("method") in {
                "deterministic_calculation", "system_diagnostic_comparison", "security_result_comparison",
            } and item.get("target") in {
                claim.claim_id for claim in claims if claim.originating_model != "vortex-deterministic"
            }
            for item in contradictions
        ):
            result.outcome = "DISAGREEMENT_RESOLVED"
            result.reasoning = (
                "Material differences were resolved against observed evidence and "
                "deterministic checks, not model agreement."
            )
        elif model_claims := [
            claim for claim in claims if claim.originating_model != "vortex-deterministic"
        ]:
            model_statuses = [claim.verification_result for claim in model_claims]
            if all(status == "SUPPORTED" for status in model_statuses if status != "OUT_OF_SCOPE"):
                result.outcome = "AGREEMENT_SUPPORTED"
                result.reasoning = "Models aligned and all important claims have supporting evidence."
            else:
                result.outcome = "AGREEMENT_UNVERIFIED"
                result.reasoning = (
                    "Models aligned, but underlying claims are not adequately verified by evidence; "
                    "agreement alone does not establish correctness."
                )
        else:
            result.outcome = "AGREEMENT_UNVERIFIED"
            result.reasoning = (
                "Models produced no assessable claims; agreement cannot be established."
            )

        result.unresolved_disagreements = unresolved
        result.resolved_disagreements = resolved
        result.model_agreement = model_agreement
        return result
