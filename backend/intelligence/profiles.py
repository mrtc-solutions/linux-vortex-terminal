"""Task-specific verification profiles.

Not every request needs multi-model Council review. Profiles decide whether
independent review is justified and which deterministic validators apply,
while preserving the user's original objective verbatim.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .types import PROFILE_IDS


@dataclass(frozen=True)
class VerificationProfile:
    profile_id: str
    label: str
    independent_review: bool
    adjudication_allowed: bool
    max_models: int
    validators: tuple[str, ...]
    evidence_expectation: str
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


PROFILES: dict[str, VerificationProfile] = {
    "general": VerificationProfile(
        "general", "General question", True, False, 2,
        ("citation_existence", "system_diagnostic_comparison"),
        "Check important factual statements against available sources; use independent review when uncertainty or consequences justify it.",
        "General questions may contain checkable facts, but do not warrant automatic third-model adjudication.",
    ),
    "research": VerificationProfile(
        "research", "Research & factual analysis", True, True, 3,
        ("citation_existence", "structured_data_validation", "deterministic_calculation"),
        "Prioritise primary evidence, source provenance, dates and consistency.",
        "Factual analysis needs independent assessment and provenance checks.",
    ),
    "data_analysis": VerificationProfile(
        "data_analysis", "Data analysis", True, True, 3,
        ("deterministic_calculation", "structured_data_validation", "citation_existence"),
        "Use deterministic calculations, validation rules and reproducible results.",
        "Arithmetic and structured data must be recomputed programmatically.",
    ),
    "coding": VerificationProfile(
        "coding", "Coding & technical task", True, True, 3,
        ("programming_validation", "structured_data_validation", "deterministic_calculation"),
        "Use syntax checks, type checks, tests and controlled execution via managed isolation.",
        "Code claims require programmatic syntax/test checks where feasible.",
    ),
    "cybersecurity": VerificationProfile(
        "cybersecurity", "Cybersecurity analysis", True, True, 3,
        ("security_result_comparison", "system_diagnostic_comparison", "configuration_comparison", "citation_existence"),
        "Use actual system and assessment evidence; distinguish indicators, suspicious activity, confirmed findings and hypotheses.",
        "Security claims must never be confirmed from model assertion alone.",
    ),
    "operational_recommendation": VerificationProfile(
        "operational_recommendation", "Operational recommendation", True, False, 2,
        ("system_diagnostic_comparison", "configuration_comparison", "citation_existence"),
        "Check whether recommendations follow from available evidence and stated constraints.",
        "Recommendations must be traced to observed evidence, not treated as facts.",
    ),
    "creative": VerificationProfile(
        "creative", "Creative / subjective task", False, False, 1,
        (),
        "No factual verification imposed unless the user explicitly asks for verification.",
        "Creative and subjective work must not be forced through multi-model factual triangulation.",
    ),
}

_CREATIVE = (
    re.compile(r"\b(write|compose|draft|brainstorm|imagine|story|poem|lyrics|slogan|creative|fiction|haiku|joke|roleplay|name for)\b", re.I),
)
_DATA = (
    re.compile(r"\b(calculate|compute|sum|average|mean|median|percentage|percent|ratio|total|statistics|dataset|csv|json|parse|table|regression)\b", re.I),
    re.compile(r"\d+\s*(?:[+\-*/^x×÷]|\bplus\b|\btimes\b|\bdivided by\b)\s*\d+", re.I),
)
_CODE = (
    re.compile(r"\b(python|javascript|typescript|rust|golang|bash|sql|function|class|bug|traceback|compile|syntax|unit test|pytest|refactor|regex|script|code)\b", re.I),
)
_SECURITY = (
    re.compile(r"\b(vulnerabilit|cve-|nmap|nuclei|nikto|port scan|exploit|malware|intrusion|threat|hardening|firewall|security assessment|pentest|suspicious)\b", re.I),
)
_RESEARCH = (
    re.compile(r"\b(research|source|citation|prove|evidence|compare studies|historical|documentation|specification|rfc|whitepaper|according to|verify whether|is it true)\b", re.I),
)
_OPERATIONAL = (
    re.compile(r"\b(recommend|should i|best way to|action plan|next steps|how should we|advice|policy|configure|setup)\b", re.I),
)


def select_profile(objective: str, *, explicit_profile: str | None = None,
                   has_operation_evidence: bool = False,
                   requires_verification: bool = False) -> VerificationProfile:
    """Deterministically pick a profile from the original objective."""
    if explicit_profile:
        key = str(explicit_profile).strip().lower()
        if key in PROFILES:
            return PROFILES[key]
    text = str(objective or "")
    if has_operation_evidence and _SECURITY[0].search(text):
        return PROFILES["cybersecurity"]
    if _DATA[0].search(text) or _DATA[1].search(text):
        return PROFILES["data_analysis"]
    if _SECURITY[0].search(text):
        return PROFILES["cybersecurity"]
    if _CODE[0].search(text):
        return PROFILES["coding"]
    if _RESEARCH[0].search(text) or requires_verification:
        return PROFILES["research"]
    if _OPERATIONAL[0].search(text):
        return PROFILES["operational_recommendation"]
    if _CREATIVE[0].search(text) and not re.search(r"\b(check|verify|validate|fact)\b", text, re.I):
        return PROFILES["creative"]
    return PROFILES["general"]


def profile_catalog() -> list[dict[str, Any]]:
    return [PROFILES[key].to_dict() for key in PROFILE_IDS]
