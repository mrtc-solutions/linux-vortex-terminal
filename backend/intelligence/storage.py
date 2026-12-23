"""Persistence for intelligence records, feedback and reviewed evaluation cases.

Uses the existing Vortex SQLite Store (0700 directory, 0600 DB, hash-chained
audit log) and honours its retention/prune controls.
"""
from __future__ import annotations

import json
from typing import Any

from .types import VerificationRecord, now_iso


def ensure_schema(store: Any) -> None:
    with store.connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS intelligence_runs (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            objective TEXT NOT NULL,
            profile TEXT NOT NULL,
            outcome TEXT NOT NULL,
            evidence_support TEXT NOT NULL,
            conversation_id TEXT,
            message_id TEXT,
            operation_id TEXT,
            record_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS intelligence_feedback (
            id TEXT PRIMARY KEY,
            record_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            category TEXT NOT NULL,
            rating INTEGER,
            comment TEXT NOT NULL,
            claim_ids_json TEXT NOT NULL,
            evidence_ids_json TEXT NOT NULL,
            model_versions_json TEXT NOT NULL,
            reviewed INTEGER NOT NULL DEFAULT 0,
            review_note TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS intelligence_eval_cases (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            source_feedback_id TEXT,
            version TEXT NOT NULL,
            suite_version TEXT NOT NULL,
            case_json TEXT NOT NULL,
            reviewed_by TEXT NOT NULL
        );
        """)
        # Upgrade pre-existing installations without dropping saved records.
        columns = {row[1] for row in db.execute("PRAGMA table_info(intelligence_runs)").fetchall()}
        if "operation_id" not in columns:
            db.execute("ALTER TABLE intelligence_runs ADD COLUMN operation_id TEXT")


def save_record(store: Any, record: VerificationRecord, *,
                conversation_id: str | None = None,
                message_id: str | None = None,
                operation_id: str | None = None) -> str:
    payload = record.to_dict()
    outcome = (record.triangulation.outcome if record.triangulation else "INSUFFICIENT_EVIDENCE")
    support = (record.triangulation.evidence_support if record.triangulation else "Unable to determine")
    with store.lock, store.connect() as db:
        db.execute(
            """INSERT OR REPLACE INTO intelligence_runs
               (id, created_at, objective, profile, outcome, evidence_support,
                conversation_id, message_id, operation_id, record_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                record.record_id, record.created_at, record.objective[:2000], record.profile,
                outcome, support, conversation_id, message_id, operation_id,
                json.dumps(payload, sort_keys=True, default=str),
            ),
        )
    try:
        store.append_audit("intelligence_verification_recorded", {
            "record_id": record.record_id,
            "profile": record.profile,
            "outcome": outcome,
            "evidence_support": support,
            "models": [a.model for a in record.assessments],
            "evidence_count": len(record.evidence_package.items),
            "claim_count": len(record.claims),
        })
    except Exception:
        pass
    return record.record_id


def get_record(store: Any, record_id: str) -> dict[str, Any] | None:
    with store.connect() as db:
        row = db.execute("SELECT record_json FROM intelligence_runs WHERE id=?", (record_id,)).fetchone()
    return json.loads(row[0]) if row else None


def list_records(store: Any, limit: int = 20) -> list[dict[str, Any]]:
    with store.connect() as db:
        rows = db.execute(
            """SELECT id, created_at, objective, profile, outcome, evidence_support,
                      conversation_id, message_id, operation_id FROM intelligence_runs
               ORDER BY created_at DESC LIMIT ?""",
            (max(1, min(limit, 100)),),
        ).fetchall()
    return [dict(row) for row in rows]


def get_record_for_operation(store: Any, operation_id: str) -> dict[str, Any] | None:
    with store.connect() as db:
        row = db.execute(
            "SELECT record_json FROM intelligence_runs WHERE operation_id=? ORDER BY created_at DESC LIMIT 1",
            (operation_id,),
        ).fetchone()
    return json.loads(row[0]) if row else None


FEEDBACK_CATEGORIES = (
    "correct_answer", "incorrect_answer", "missing_information",
    "misinterpreted_evidence", "poor_recommendation",
    "incorrect_source_attribution", "other",
)


def save_feedback(store: Any, *, record_id: str, category: str, comment: str = "",
                  rating: int | None = None, claim_ids: list[str] | None = None,
                  evidence_ids: list[str] | None = None,
                  model_versions: list[str] | None = None,
                  reviewed: bool = False, review_note: str = "") -> dict[str, Any]:
    import secrets
    if category not in FEEDBACK_CATEGORIES:
        raise ValueError(f"unsupported feedback category: {category}")
    record = get_record(store, record_id)
    if record is None:
        raise ValueError("intelligence record was not found")
    item = {
        "id": "ifb-" + secrets.token_hex(12),
        "record_id": record_id,
        "created_at": now_iso(),
        "category": str(category or "")[:80],
        "rating": max(1, min(int(rating), 5)) if rating is not None else None,
        "comment": str(comment or "")[:2000],
        "claim_ids": [str(cid) for cid in (claim_ids or [])[:30]],
        "evidence_ids": [str(eid) for eid in (evidence_ids or [])[:30]],
        "model_versions": [str(model) for model in (model_versions or [
            f"{m.get('provider')}:{m.get('model')}" for m in (record.get("models_consulted") or [])
        ])][:12],
        "reviewed": bool(reviewed),
        "review_note": str(review_note or "")[:1000],
    }
    with store.lock, store.connect() as db:
        db.execute(
            """INSERT INTO intelligence_feedback
               (id, record_id, created_at, category, rating, comment, claim_ids_json,
                evidence_ids_json, model_versions_json, reviewed, review_note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item["id"], item["record_id"], item["created_at"], item["category"],
                item["rating"], item["comment"],
                json.dumps(item["claim_ids"], sort_keys=True),
                json.dumps(item["evidence_ids"], sort_keys=True),
                json.dumps(item["model_versions"], sort_keys=True),
                1 if item["reviewed"] else 0, item["review_note"],
            ),
        )
    try:
        store.append_audit("intelligence_feedback_recorded", {
            "feedback_id": item["id"], "record_id": record_id,
            "category": item["category"], "reviewed": item["reviewed"],
        })
    except Exception:
        pass
    return item


def list_feedback(store: Any, limit: int = 50, *, reviewed_only: bool = False) -> list[dict[str, Any]]:
    where = "WHERE reviewed=1" if reviewed_only else ""
    with store.connect() as db:
        rows = db.execute(
            f"SELECT * FROM intelligence_feedback {where} ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        ).fetchall()
    return [{
        **dict(row),
        "claim_ids": json.loads(row["claim_ids_json"]),
        "evidence_ids": json.loads(row["evidence_ids_json"]),
        "model_versions": json.loads(row["model_versions_json"]),
        "reviewed": bool(row["reviewed"]),
    } for row in rows]


def save_eval_case(store: Any, *, feedback_id: str, case: dict[str, Any],
                   reviewed_by: str, suite_version: str = "v1") -> dict[str, Any]:
    """Promote a human-reviewed correction into a versioned evaluation case.

    Never called by automatic rating ingestion; requires an explicit reviewer.
    """
    import secrets
    case_id = "case-" + secrets.token_hex(10)
    item = dict(case)
    item["id"] = case_id
    item["source_feedback_id"] = feedback_id
    with store.lock, store.connect() as db:
        db.execute(
            """INSERT INTO intelligence_eval_cases
               (id, created_at, source_feedback_id, version, suite_version, case_json, reviewed_by)
               VALUES (?,?,?,?,?,?,?)""",
            (
                case_id, now_iso(), feedback_id, "1", suite_version,
                json.dumps(item, sort_keys=True, default=str), str(reviewed_by)[:120],
            ),
        )
    return item


def list_eval_cases(store: Any, limit: int = 100) -> list[dict[str, Any]]:
    with store.connect() as db:
        rows = db.execute(
            "SELECT case_json, reviewed_by, suite_version FROM intelligence_eval_cases ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 300)),),
        ).fetchall()
    return [{**json.loads(row[0]), "reviewed_by": row[1], "suite_version": row[2]} for row in rows]


def prune(store: Any, cutoff: str) -> dict[str, int]:
    with store.lock, store.connect() as db:
        runs = db.execute("DELETE FROM intelligence_runs WHERE created_at < ?", (cutoff,)).rowcount
        feedback = db.execute(
            "DELETE FROM intelligence_feedback WHERE reviewed=0 AND created_at < ?", (cutoff,)
        ).rowcount
    return {"intelligence_runs_deleted": int(runs), "intelligence_feedback_deleted": int(feedback)}
