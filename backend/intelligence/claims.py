"""Structured claim extraction and evidence-reference validation.

Model responses are untrusted. Their claims are parsed into the fixed claim
contract; model-supplied verification statuses, trust levels and evidence
IDs are never accepted as authority. Evidence IDs are filtered against the
actual evidence package, and fabricated IDs are preserved as violations.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .types import (
    CLAIM_CATEGORIES,
    VERIFICATION_METHODS,
    VERIFICATION_STATUSES,
    Claim,
    canonical,
)

_EVIDENCE_ID_RE = re.compile(r"\bev-[a-f0-9]{12}\b")
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(-?\d+(?:\.\d+)?)\s*(%|gb|mb|kb|tb|ms|s|seconds?|bytes?|ports?|files?|lines?|processes?)?\b",
    re.I,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_INSTRUCTION_OR_META = re.compile(
    r"^(?:as an ai|i cannot|note:|disclaimer:|summary:|answer:|findings?:|conclusion:|caveat:)\s*",
    re.I,
)


def _sentences(text: str) -> list[str]:
    raw = _SENTENCE_SPLIT.split(str(text or "").strip())
    out: list[str] = []
    for part in raw:
        cleaned = re.sub(r"\s+", " ", part).strip(" -*\t\r\n")
        if len(cleaned) >= 18:
            out.append(cleaned[:600])
    return out[:20]


def classify_claim(statement: str, declared: str | None = None) -> str:
    """Normalise a category to the fixed enum; never trust an unknown label."""
    if declared:
        upper = str(declared).strip().upper()
        if upper in CLAIM_CATEGORIES:
            return upper
    lower = statement.lower()
    if any(token in lower for token in (
        "recommend", "should ", "you ought", "consider ", "next step", "apply ", "upgrade ", "install ",
    )):
        return "RECOMMENDATION"
    if any(token in lower for token in (
        "cannot be determined", "unknown", "not enough evidence", "insufficient evidence", "no evidence provided",
    )):
        return "UNKNOWN"
    if any(token in lower for token in (
        "assuming", "assume", "presumably", "likely", "probably", "if ", "might ", "may ", "could be",
    )):
        return "ASSUMPTION"
    if any(token in lower for token in (
        "therefore", "this suggests", "this indicates", "implies", "in conclusion", "because ", "suggests that",
    )):
        return "INFERENCE"
    if any(token in lower for token in (
        "observed", "exit code", "output shows", "stdout", "command returned", "currently running", "we saw",
    )):
        return "OBSERVATION"
    return "FACT"


def _clean_ids(raw: Any, valid_ids: set[str]) -> tuple[list[str], list[str]]:
    candidates: list[str] = []
    if isinstance(raw, str):
        candidates = _EVIDENCE_ID_RE.findall(raw)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                candidates.extend(_EVIDENCE_ID_RE.findall(item))
    valid: list[str] = []
    invalid: list[str] = []
    for cid in candidates:
        if cid in valid_ids:
            if cid not in valid:
                valid.append(cid)
        elif cid not in invalid:
            invalid.append(cid)
    return valid, invalid


def extract_number(statement: str) -> tuple[float | None, str]:
    """Extract a claimed numeric result for deterministic recomputation.

    When a statement contains an arithmetic expression plus a claimed result
    ("17 * 23 is 400"), the result is the final numeric value after the
    result phrase; otherwise a single unambiguous number is used.
    """
    matches = _NUMBER_RE.findall(statement)
    if not matches:
        return None, ""
    if len(matches) == 1:
        raw, unit = matches[0]
        try:
            return float(raw), str(unit or "").lower()
        except ValueError:
            return None, ""
    result_clause = re.search(
        r"(?:\bis\b|\bequals?\b|\bresults?\s+in\b|=)\s*(-?\d+(?:\.\d+)?)\s*(%|gb|mb|kb|tb|ms|s|seconds?|bytes?|ports?|files?)?\b",
        statement, re.I,
    )
    candidate = result_clause.group(1) if result_clause else matches[-1][0]
    unit = (result_clause.group(2) if result_clause else matches[-1][1]) or ""
    try:
        return float(candidate), str(unit).lower()
    except ValueError:
        return None, ""


def parse_model_response(text: str) -> tuple[str, dict[str, Any], list[str]]:
    """Coerce a model response into (narrative, structured, parse_warnings).

    Malformed JSON is handled safely: the raw text is retained as narrative
    and the parse failure is disclosed rather than silently discarding output.
    """
    raw = str(text or "").strip()
    warnings: list[str] = []
    if not raw:
        return "", {}, ["Model returned an empty response."]
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return str(parsed.get("answer") or parsed.get("response") or parsed.get("summary") or "").strip(), parsed, warnings
        warnings.append("Structured JSON was not an object; treated as narrative text.")
        return raw, {}, warnings
    except ValueError:
        # Tolerate fenced JSON blocks emitted by smaller local models.
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
        if fenced:
            try:
                parsed = json.loads(fenced.group(1))
                if isinstance(parsed, dict):
                    return str(parsed.get("answer") or parsed.get("response") or parsed.get("summary") or "").strip(), parsed, warnings
            except ValueError:
                pass
        warnings.append("Response was not valid JSON; deterministic claim extraction used raw narrative.")
        return raw, {}, warnings


class ClaimExtractor:
    """Extract atomic, evidence-linked claims from untrusted model assessments."""

    def __init__(self, valid_evidence_ids: set[str]) -> None:
        self.valid_evidence_ids = set(valid_evidence_ids)

    def extract(self, *, model: str, role: str, response_text: str,
                structured: dict[str, Any] | None = None) -> list[Claim]:
        structured = structured or {}
        narrative, _, _ = parse_model_response(response_text)
        raw_claims = structured.get("claims")
        entries: list[dict[str, Any]] = []
        if isinstance(raw_claims, list):
            for item in raw_claims[:20]:
                if isinstance(item, dict):
                    statement = str(item.get("statement") or item.get("claim") or "").strip()
                    if len(statement) >= 12:
                        entries.append({
                            "statement": statement[:600],
                            "category": item.get("category"),
                            "supporting_evidence_ids": item.get("supporting_evidence_ids")
                                                       or item.get("evidence_ids") or item.get("evidence_refs"),
                            "contradicting_evidence_ids": item.get("contradicting_evidence_ids"),
                        })
        # Always also extract from the narrative so a malformed or partial JSON
        # payload cannot hide material factual statements.
        for sentence in _sentences(narrative):
            if any(entry["statement"] == sentence for entry in entries):
                continue
            entries.append({"statement": sentence, "category": None, "supporting_evidence_ids": None,
                            "contradicting_evidence_ids": None})
        # Structured fact_summary / unknowns are material claims too.
        for field_name in ("fact_summary", "meaning", "unknowns", "caution"):
            value = str(structured.get(field_name) or "").strip()
            if value:
                for sentence in _sentences(value):
                    if not any(entry["statement"] == sentence for entry in entries):
                        entries.append({"statement": sentence, "category": None,
                                        "supporting_evidence_ids": None, "contradicting_evidence_ids": None})

        claims: list[Claim] = []
        seen: set[str] = set()
        for index, entry in enumerate(entries[:24]):
            statement = _INSTRUCTION_OR_META.sub("", str(entry["statement"])).strip()
            if len(statement) < 12:
                continue
            statement = statement[:600]
            normalized = re.sub(r"\W+", " ", statement.lower()).strip()
            fingerprint = hashlib.sha256(canonical({"model": model, "statement": normalized}).encode()).hexdigest()[:10]
            claim_id = f"cl-{fingerprint}"
            if claim_id in seen or normalized in seen:
                continue
            seen.add(claim_id)
            seen.add(normalized)
            supporting, bad_support = _clean_ids(entry.get("supporting_evidence_ids"), self.valid_evidence_ids)
            contradicting, bad_contra = _clean_ids(entry.get("contradicting_evidence_ids"), self.valid_evidence_ids)
            in_text_ids = _EVIDENCE_ID_RE.findall(statement)
            for cid in in_text_ids:
                if cid in self.valid_evidence_ids and cid not in supporting:
                    supporting.append(cid)
                elif cid not in self.valid_evidence_ids:
                    bad_support.append(cid)
            number, unit = extract_number(statement)
            claims.append(Claim(
                claim_id=claim_id,
                statement=statement,
                category=classify_claim(statement, entry.get("category")),
                originating_model=str(model),
                role=str(role),
                supporting_evidence_ids=supporting,
                contradicting_evidence_ids=contradicting,
                verification_method="none",
                # A model can NEVER assign its own verification status.
                verification_result="UNVERIFIED" if "UNVERIFIED" in VERIFICATION_STATUSES else "UNVERIFIED",
                remaining_uncertainty="Pending deterministic and evidence verification.",
                invalid_citation_ids=sorted(set(bad_support + bad_contra)),
                numerical_value=number,
                numerical_unit=unit,
            ))
        return claims

    @staticmethod
    def normalize_method(method: Any) -> str:
        candidate = str(method or "").strip().lower()
        for known in VERIFICATION_METHODS:
            if known == candidate:
                return known
        return "none"
