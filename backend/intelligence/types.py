"""Stable contracts for the evidence-grounded intelligence engine.

Every record is plain-serialisable so it can be persisted in the existing
SQLite store, returned by the sidecar API and rendered by the UI. No model
output can set an evidence ID, a verification result, a trust level or an
execution outcome — those fields are populated only by deterministic code.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

EVIDENCE_SOURCE_TYPES = (
    "tool_output",          # actual output of an approved executed command
    "os_observation",       # read-only OS / hardware / runtime observation
    "log",                  # log or diagnostic record
    "user_file",            # user-provided document or file
    "application_record",   # existing conversation/task/finding/report record
    "deterministic_calculation",
    "retrieved_document",   # external docs, only via approved retrieval
    "security_assessment",  # actual scan/assessment artifact
    "planned_command",      # planned but NOT executed — never proof of outcome
    "user_objective",       # the original user request itself
)
TRUST_LEVELS = ("authoritative", "observed", "documented", "untrusted")

CLAIM_CATEGORIES = (
    "OBSERVATION",      # directly observed information
    "FACT",             # a factual statement that should be verifiable
    "INFERENCE",        # a conclusion drawn from available evidence
    "ASSUMPTION",       # presumed but not established
    "RECOMMENDATION",   # suggested course of action
    "UNKNOWN",          # cannot presently be established
)
VERIFICATION_STATUSES = (
    "SUPPORTED",
    "PARTIALLY_SUPPORTED",
    "CONTRADICTED",
    "UNVERIFIED",
    "INSUFFICIENT_EVIDENCE",
    "OUT_OF_SCOPE",
)
TRIANGULATION_OUTCOMES = (
    "AGREEMENT_SUPPORTED",
    "AGREEMENT_UNVERIFIED",
    "DISAGREEMENT_RESOLVED",
    "DISAGREEMENT_UNRESOLVED",
    "SINGLE_MODEL_ANALYSIS",
    "INSUFFICIENT_EVIDENCE",
)
EVIDENCE_SUPPORT_CLASSES = (
    "High evidence support",
    "Moderate evidence support",
    "Limited evidence support",
    "Unverified",
    "Contradicted",
    "Unable to determine",
)
VERIFICATION_METHODS = (
    "evidence_exact_match",
    "evidence_substring",
    "deterministic_calculation",
    "structured_data_validation",
    "system_diagnostic_comparison",
    "security_result_comparison",
    "programming_validation",
    "configuration_comparison",
    "citation_existence",
    "semantic_evidence_review",
    "none",
)
CHECK_OUTCOMES = ("MATCH", "MISMATCH", "INCONCLUSIVE", "NOT_APPLICABLE")
PROFILE_IDS = (
    "general",
    "research",
    "data_analysis",
    "coding",
    "cybersecurity",
    "operational_recommendation",
    "creative",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _as_dict(value: Any) -> dict[str, Any]:
    return value.to_dict() if hasattr(value, "to_dict") else dict(value or {})


@dataclass
class EvidenceItem:
    """One traceable, immutable piece of evidence.

    ``evidence_id`` and ``content_hash`` are computed by EvidenceEngine from
    the underlying data. They are never accepted from a model response.
    """
    evidence_id: str
    source_type: str
    source_reference: str
    content: str
    timestamp: str
    scope: str
    content_hash: str
    trust_level: str = "untrusted"
    execution_metadata: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False
    omitted_chars: int = 0
    omitted_note: str = ""
    injection_suspected: bool = False
    included_in_model_prompt: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvidenceItem":
        allowed = {k: v for k, v in dict(data or {}).items() if k in cls.__dataclass_fields__}
        return cls(**allowed)


@dataclass
class EvidencePackage:
    """The identical evidence bundle given independently to every model."""
    objective: str
    items: list[EvidenceItem] = field(default_factory=list)
    omitted: list[dict[str, Any]] = field(default_factory=list)
    injection_flags: list[dict[str, Any]] = field(default_factory=list)
    fingerprint: str = ""
    created_at: str = field(default_factory=now_iso)

    def ids(self) -> set[str]:
        return {item.evidence_id for item in self.items}

    def by_id(self, evidence_id: str) -> EvidenceItem | None:
        return next((item for item in self.items if item.evidence_id == evidence_id), None)

    def refresh_fingerprint(self) -> str:
        payload = {
            "objective": self.objective,
            "items": [
                {
                    "id": item.evidence_id,
                    "hash": item.content_hash,
                    "included": item.included_in_model_prompt,
                    "source": item.source_type,
                    "ref": item.source_reference,
                }
                for item in self.items
            ],
            "omitted": self.omitted,
        }
        self.fingerprint = sha256_text(canonical(payload))[:24]
        return self.fingerprint

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "fingerprint": self.fingerprint,
            "created_at": self.created_at,
            "item_count": len(self.items),
            "included_count": sum(1 for item in self.items if item.included_in_model_prompt),
            "items": [item.to_dict() for item in self.items],
            "omitted": list(self.omitted),
            "injection_flags": list(self.injection_flags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvidencePackage":
        data = dict(data or {})
        return cls(
            objective=str(data.get("objective") or ""),
            items=[EvidenceItem.from_dict(item) for item in (data.get("items") or []) if isinstance(item, dict)],
            omitted=list(data.get("omitted") or []),
            injection_flags=list(data.get("injection_flags") or []),
            fingerprint=str(data.get("fingerprint") or ""),
            created_at=str(data.get("created_at") or now_iso()),
        )


@dataclass
class Claim:
    """One atomic claim extracted from a model assessment."""
    claim_id: str
    statement: str
    category: str
    originating_model: str
    role: str
    supporting_evidence_ids: list[str] = field(default_factory=list)
    contradicting_evidence_ids: list[str] = field(default_factory=list)
    verification_method: str = "none"
    verification_result: str = "UNVERIFIED"
    remaining_uncertainty: str = ""
    rationale: str = ""
    invalid_citation_ids: list[str] = field(default_factory=list)
    deterministic_check_ids: list[str] = field(default_factory=list)
    numerical_value: float | None = None
    numerical_unit: str = ""
    compared_to: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Claim":
        allowed = {k: v for k, v in dict(data or {}).items() if k in cls.__dataclass_fields__}
        return cls(**allowed)


@dataclass
class DeterministicCheck:
    """Result of a programmatic, non-LLM verification."""
    check_id: str
    method: str
    target: str
    outcome: str
    expected: str = ""
    observed: str = ""
    supporting_evidence_ids: list[str] = field(default_factory=list)
    contradicting_evidence_ids: list[str] = field(default_factory=list)
    details: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ModelAssessment:
    """One independent model's stored answer plus its parsed claims."""
    model: str
    provider: str
    role: str
    state: str
    response_text: str = ""
    structured: dict[str, Any] = field(default_factory=dict)
    claims: list[Claim] = field(default_factory=list)
    evidence_fingerprint: str = ""
    evidence_ids_received: list[str] = field(default_factory=list)
    unload_requested: bool = False
    unload_state: str = ""
    latency_ms: int = 0
    error: str = ""
    completed_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "claims": [claim.to_dict() for claim in self.claims],
        }


@dataclass
class TriangulationResult:
    outcome: str
    evidence_support: str
    resolved_disagreements: list[dict[str, Any]] = field(default_factory=list)
    unresolved_disagreements: list[dict[str, Any]] = field(default_factory=list)
    contradictions: list[dict[str, Any]] = field(default_factory=list)
    claim_verdicts: list[dict[str, Any]] = field(default_factory=list)
    missing_evidence: list[str] = field(default_factory=list)
    reasoning: str = ""
    model_agreement: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SynthesisResult:
    answer: str
    sections: list[dict[str, Any]] = field(default_factory=list)
    evidence_support: str = "Unable to determine"
    verification_status: str = "INSUFFICIENT_EVIDENCE"
    used_claim_ids: list[str] = field(default_factory=list)
    evidence_ids_cited: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    evidence_gaps: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VerificationRecord:
    """Complete, auditable record for one evidence-grounded answer."""
    record_id: str
    objective: str
    profile: str
    created_at: str = field(default_factory=now_iso)
    evidence_package: EvidencePackage = field(default_factory=lambda: EvidencePackage(objective=""))
    assessments: list[ModelAssessment] = field(default_factory=list)
    checks: list[DeterministicCheck] = field(default_factory=list)
    claims: list[Claim] = field(default_factory=list)
    triangulation: TriangulationResult | None = None
    synthesis: SynthesisResult | None = None
    model_roster: list[dict[str, Any]] = field(default_factory=list)
    resource_mode: str = "sequential"
    latency_ms: int = 0
    peak_memory_kb: int | None = None
    authority_boundary: str = (
        "Models analysed untrusted evidence only. Guardian, planner and "
        "ExecutionManager remain the sole execution authority."
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "objective": self.objective,
            "profile": self.profile,
            "created_at": self.created_at,
            "evidence": self.evidence_package.to_dict(),
            "models_consulted": [
                {
                    "model": item.model,
                    "provider": item.provider,
                    "role": item.role,
                    "state": item.state,
                    "latency_ms": item.latency_ms,
                    "evidence_fingerprint": item.evidence_fingerprint,
                    "evidence_ids_received": item.evidence_ids_received,
                    "unload_requested": item.unload_requested,
                    "unload_state": item.unload_state,
                    "error": item.error,
                    "response_text": item.response_text[:4000],
                    "structured": item.structured,
                    "claim_count": len(item.claims),
                }
                for item in self.assessments
            ],
            "deterministic_checks": [check.to_dict() for check in self.checks],
            "claims": [claim.to_dict() for claim in self.claims],
            "triangulation": self.triangulation.to_dict() if self.triangulation else None,
            "synthesis": self.synthesis.to_dict() if self.synthesis else None,
            "model_roster": self.model_roster,
            "resource_mode": self.resource_mode,
            "latency_ms": self.latency_ms,
            "peak_memory_kb": self.peak_memory_kb,
            "authority_boundary": self.authority_boundary,
        }
