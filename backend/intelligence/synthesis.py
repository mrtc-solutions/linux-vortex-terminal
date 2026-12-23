"""Vortex Answer Synthesis Engine.

Constructs one coherent final answer exclusively from the verified claim
ledger and explicitly identified evidence. It never concatenates whole model
responses, never picks a winning model, never converts assumptions into facts,
and never fabricates claims or confidence percentages.
"""
from __future__ import annotations

import re
from typing import Any

from .types import (
    Claim,
    EvidencePackage,
    SynthesisResult,
    TriangulationResult,
)

_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "what", "which", "when", "where", "why", "how", "does", "did", "please",
    "about", "into", "have", "has", "been", "will", "would", "should", "could",
}


def _tokens(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9_.-]{3,}", str(text or "").lower()) if word not in _STOP}


class AnswerSynthesizer:
    def __init__(self, objective: str, package: EvidencePackage) -> None:
        self.objective = str(objective or "")
        self.package = package
        self.objective_tokens = _tokens(self.objective)

    def _relevance(self, claim: Claim) -> int:
        return len(self.objective_tokens & _tokens(claim.statement))

    def _citation(self, claim: Claim) -> str:
        ids = [cid for cid in claim.supporting_evidence_ids if cid in self.package.ids()]
        return f" [Evidence: {', '.join(ids[:3])}]" if ids else " [No supporting evidence ID]"

    def synthesize(self, claims: list[Claim], triangulation: TriangulationResult) -> SynthesisResult:
        ordered = sorted(claims, key=lambda c: (-self._relevance(c), c.category, c.claim_id))
        seen: set[str] = set()
        unique: list[Claim] = []
        for claim in ordered:
            key = re.sub(r"\W+", " ", claim.statement.lower()).strip()
            if key in seen:
                continue
            seen.add(key)
            unique.append(claim)

        established = [
            c for c in unique
            if c.verification_result == "SUPPORTED" and c.category in {"OBSERVATION", "FACT", "INFERENCE"}
        ]
        partial = [c for c in unique if c.verification_result == "PARTIALLY_SUPPORTED"]
        unverified = [c for c in unique if c.verification_result in {"UNVERIFIED", "INSUFFICIENT_EVIDENCE"}
                      and c.category not in {"RECOMMENDATION"}]
        contradicted = [c for c in unique if c.verification_result == "CONTRADICTED"]
        recommendations = [c for c in unique if c.category == "RECOMMENDATION"
                           and c.verification_result != "CONTRADICTED"]
        assumptions = [c.statement for c in unique if c.category == "ASSUMPTION"]
        gaps = list(triangulation.missing_evidence)

        sections: list[dict[str, Any]] = []
        answer_parts: list[str] = []
        used_claim_ids: list[str] = []
        cited_ids: list[str] = []

        def add_section(title: str, kind: str, bullets: list[str], claim_ids: list[str] | None = None) -> None:
            if not bullets:
                return
            sections.append({"title": title, "kind": kind, "bullets": bullets})
            answer_parts.append(title + "\n" + "\n".join(bullets))
            if claim_ids:
                used_claim_ids.extend(claim_ids)

        # 1. Directly address the original objective with verified findings.
        if established:
            bullets = []
            for claim in established[:10]:
                bullets.append(f"- {claim.statement}{self._citation(claim)}")
                cited_ids.extend(claim.supporting_evidence_ids)
            add_section("Verified findings", "verified", bullets, [c.claim_id for c in established[:10]])
        else:
            add_section(
                "Verified findings", "insufficient",
                ["- No claim was established by the available evidence. Vortex does not present "
                 "model agreement as verified fact."],
            )

        # 2. Interpretations with partial or limited support, clearly labelled.
        partial_bullets = [
            f"- Partially supported ({claim.category.lower()}): {claim.statement}{self._citation(claim)}"
            f" Remaining uncertainty: {claim.remaining_uncertainty}"
            for claim in partial[:8]
        ]
        unverified_bullets = [
            f"- Unverified / insufficient evidence ({claim.category.lower()}): {claim.statement}"
            + (f" [{', '.join(claim.supporting_evidence_ids[:3])}]" if claim.supporting_evidence_ids else "")
            + (f" — {claim.remaining_uncertainty}" if claim.remaining_uncertainty else "")
            for claim in unverified[:8]
        ]
        add_section("Interpretations and unverified claims", "interpretation",
                    partial_bullets + unverified_bullets,
                    [c.claim_id for c in (partial[:8] + unverified[:8])])

        # 3. Contradicted claims and resolved/unresolved disagreements.
        contradiction_bullets = [
            f"- Not supported / contradicted: {claim.statement}"
            + (f" [Contradicting evidence: {', '.join(claim.contradicting_evidence_ids[:3])}]"
               if claim.contradicting_evidence_ids else "")
            + (f" — {claim.remaining_uncertainty}" if claim.remaining_uncertainty else "")
            for claim in contradicted[:8]
        ]
        for item in triangulation.resolved_disagreements[:4]:
            contradiction_bullets.append(f"- Resolved disagreement: {item.get('resolution', '')}")
        for item in triangulation.unresolved_disagreements[:4]:
            contradiction_bullets.append(
                f"- Unresolved disagreement: {item.get('left', '')[:180]} versus "
                f"{item.get('right', '')[:180]}. {item.get('resolution', '')}"
            )
        add_section("Contradictions and disagreements", "contradiction", contradiction_bullets,
                    [c.claim_id for c in contradicted[:8]])

        # 4. Recommendations — kept distinct from observed results.
        rec_bullets = [
            f"- Recommendation (not an observed result): {claim.statement}{self._citation(claim)}"
            for claim in recommendations[:8]
        ]
        add_section("Recommendations", "recommendation", rec_bullets,
                    [c.claim_id for c in recommendations[:8]])
        if rec_bullets:
            sections.append({
                "title": "Execution authority",
                "kind": "authority",
                "bullets": ["- Any action arising from these recommendations still requires the "
                            "deterministic planner and Guardian approval before execution."],
            })

        # 5. Assumptions, evidence gaps and verification status.
        assumption_bullets = [f"- Assumption (not established): {text}" for text in assumptions[:6]]
        add_section("Assumptions", "assumption", assumption_bullets)
        if gaps:
            add_section("Missing evidence and limitations", "gap", [f"- {gap}" for gap in gaps[:8]])
        status_bullet = (
            f"- Final verification status: {triangulation.outcome.replace('_', ' ').title()} · "
            f"Evidence support: {triangulation.evidence_support}. "
            "Agreement between models alone does not increase evidence support."
        )
        sections.append({"title": "Verification status", "kind": "status", "bullets": [status_bullet]})
        answer_parts.append("Verification status\n" + status_bullet)

        header = f"Objective: {self.objective}"
        answer = (header + "\n\n" + "\n\n".join(answer_parts)).strip()
        return SynthesisResult(
            answer=answer,
            sections=sections,
            evidence_support=triangulation.evidence_support,
            verification_status=triangulation.outcome,
            used_claim_ids=list(dict.fromkeys(used_claim_ids)),
            evidence_ids_cited=list(dict.fromkeys(cited_ids)),
            recommendations=[claim.statement for claim in recommendations[:8]],
            assumptions=assumptions[:8],
            evidence_gaps=gaps[:8],
            limitations=[
                "Confidence is expressed only as evidence support, not a model-supplied percentage.",
                "No model in this analysis can authorise, approve or execute a system action.",
            ],
        )
