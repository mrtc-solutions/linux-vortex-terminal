"""Human feedback and reviewed-correction promotion.

User ratings are NEVER automatic ground truth. A rating is stored with the
interaction, model versions, claim records and evidence references. Only an
explicitly reviewed correction may become an evaluation case; no feedback
changes model approval status or fine-tunes a model.
"""
from __future__ import annotations

from typing import Any

from .storage import get_record, save_eval_case, save_feedback

FEEDBACK_CATEGORIES = (
    "correct_answer",
    "incorrect_answer",
    "missing_information",
    "misinterpreted_evidence",
    "poor_recommendation",
    "incorrect_source_attribution",
    "other",
)


class FeedbackEngine:
    def __init__(self, store: Any) -> None:
        self.store = store

    def record(self, *, record_id: str, category: str, comment: str = "",
               rating: int | None = None, claim_ids: list[str] | None = None,
               evidence_ids: list[str] | None = None) -> dict[str, Any]:
        if category not in FEEDBACK_CATEGORIES:
            raise ValueError(f"unsupported feedback category: {category}")
        return save_feedback(
            self.store,
            record_id=record_id,
            category=category,
            comment=comment,
            rating=rating,
            claim_ids=claim_ids,
            evidence_ids=evidence_ids,
            reviewed=False,
        )

    def review(self, *, feedback_id: str, reviewer: str, note: str,
               expected_outcome: str, expected_claims: list[str] | None = None,
               authoritative_evidence_ids: list[str] | None = None) -> dict[str, Any]:
        """Promote a human-reviewed correction into a versioned evaluation case.

        ``reviewer`` and ``note`` are mandatory so no automated rating can
        silently become an evaluation oracle. Model approval status is never
        modified here.
        """
        from .storage import list_feedback
        from .types import now_iso
        items = [item for item in list_feedback(self.store, 200) if item["id"] == feedback_id]
        if not items:
            raise ValueError("feedback item was not found")
        item = items[0]
        record = get_record(self.store, item["record_id"])
        if record is None:
            raise ValueError("linked intelligence record was not found")
        if not str(reviewer or "").strip() or not str(note or "").strip():
            raise ValueError("reviewer identity and review note are required")
        if not str(expected_outcome or "").strip():
            raise ValueError("expected_outcome is required for an evaluation case")
        with self.store.lock, self.store.connect() as db:
            db.execute(
                "UPDATE intelligence_feedback SET reviewed=1, review_note=? WHERE id=?",
                (str(note)[:1000], feedback_id),
            )
        case = {
            "objective": record.get("objective", ""),
            "profile": record.get("profile", "general"),
            "category": item["category"],
            "expected_outcome": str(expected_outcome)[:400],
            "expected_claims": [str(value)[:400] for value in (expected_claims or [])[:12]],
            "authoritative_evidence_ids": [str(value) for value in (authoritative_evidence_ids or [])[:20]],
            "source_record_id": item["record_id"],
            "source_feedback_id": feedback_id,
            "reviewer": str(reviewer)[:120],
            "review_note": str(note)[:1000],
            "created_at": now_iso(),
            "oracle_basis": "human-reviewed correction",
        }
        saved = save_eval_case(
            self.store, feedback_id=feedback_id, case=case,
            reviewed_by=str(reviewer), suite_version="reviewed-cases-v1",
        )
        try:
            self.store.append_audit("intelligence_case_reviewed", {
                "feedback_id": feedback_id, "case_id": saved["id"], "reviewer": str(reviewer)[:120],
            })
        except Exception:
            pass
        return saved

    @staticmethod
    def routes_to_model_selection(case: dict[str, Any]) -> bool:
        """Reviewed cases may inform routing/benchmarking; never auto-approve models."""
        return case.get("oracle_basis") == "human-reviewed correction"
