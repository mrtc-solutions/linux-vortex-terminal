"""Evidence-grounded intelligence, model triangulation and answer verification.

Authority rule (never relaxed here):
    AI models -> Planner -> Guardian -> Typed Adapter -> ExecutionManager

Models in this package only analyse, review and synthesise. They never
authorise actions, generate evidence IDs, claim tool execution, or alter
the Guardian's decision. Evidence, deterministic checks and observed
execution results outrank model agreement.
"""
from __future__ import annotations

__all__ = [
    "EvidenceEngine",
    "EvidencePackage",
    "EvidenceItem",
    "Claim",
    "ClaimExtractor",
    "IntelligenceEngine",
]

from .types import Claim, EvidenceItem, EvidencePackage  # noqa: E402
from .evidence import EvidenceEngine  # noqa: E402
from .claims import ClaimExtractor  # noqa: E402
from .engine import IntelligenceEngine  # noqa: E402
