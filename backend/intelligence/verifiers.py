"""Deterministic claim verification — non-LLM validation wherever possible.

Calculations are recomputed with a bounded AST interpreter (never ``eval``),
structured data is parsed programmatically, system/security claims are checked
against actual command outputs and assessment artifacts, code snippets get
syntax checks, and citations are checked for existence in the evidence package.
Where a programmatic check cannot decide, it returns INCONCLUSIVE instead of
inventing verification.
"""
from __future__ import annotations

import ast
import hashlib
import json
import operator
import re
import xml.etree.ElementTree as ET
from typing import Any

from .types import (
    CHECK_OUTCOMES,
    VERIFICATION_METHODS,
    Claim,
    DeterministicCheck,
    EvidenceItem,
    EvidencePackage,
    canonical,
    sha256_text,
)

_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_OPERATOR = r"(?:\s+[+\-*/]\s+|\s*[x×÷]\s*)"
_EXPR_RE = re.compile(
    r"(?<!\w)(-?\d+(?:\.\d+)?(?:" + _OPERATOR + r"-?\d+(?:\.\d+)?)+)(?!\w)", re.I
)
_WORD_EXPR_RE = re.compile(
    r"(?<!\w)(-?\d+(?:\.\d+)?)\s*(plus|minus|times|multiplied by|divided by)\s*(-?\d+(?:\.\d+)?)(?!\w)",
    re.I,
)
_NUMBERS_RE = re.compile(r"(?<![A-Za-z0-9_])(\d+(?:\.\d+)?)(?![A-Za-z0-9_])")
_CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,7}\b", re.I)
_PORT_RE = re.compile(r"\bport\s+(\d{1,5})\b", re.I)
_EXIT_RE = re.compile(r"exit\s+code\s+(-?\d+)", re.I)
_KV_RE = re.compile(r"\b([A-Za-z0-9_.-]{2,40})\s*[:=]\s*([A-Za-z0-9_./:-]{1,80})")


def safe_arithmetic(expression: str) -> float | None:
    """Evaluate a bounded numeric expression without eval/exec."""
    raw = str(expression or "").strip().lower()
    raw = raw.replace("×", "*").replace("÷", "/").replace("^", "**")
    raw = re.sub(r"\bx\b", "*", raw)
    raw = re.sub(r"\s+", " ", raw)
    if not raw or len(raw) > 160 or not re.fullmatch(r"[0-9+\-*/(). %]+", raw):
        return None
    try:
        tree = ast.parse(raw, mode="eval")
    except (SyntaxError, ValueError):
        return None

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left, right = _eval(node.left), _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 8:
                raise ValueError("exponent too large")
            return float(_BIN_OPS[type(node.op)](left, right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return float(_UNARY_OPS[type(node.op)](_eval(node.operand)))
        raise ValueError("unsupported expression node")

    try:
        value = _eval(tree)
    except (ValueError, ZeroDivisionError, OverflowError, TypeError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def extract_calculation(objective: str) -> tuple[str, float] | None:
    """Find a deterministic calculation directly requested by the objective."""
    text = str(objective or "")
    match = _EXPR_RE.search(text)
    if match:
        value = safe_arithmetic(match.group(1))
        if value is not None:
            return match.group(1).strip(), value
    for match in _WORD_EXPR_RE.finditer(text):
        left, word, right = float(match.group(1)), match.group(2).lower(), float(match.group(3))
        op = {"plus": operator.add, "minus": operator.sub, "times": operator.mul,
              "multiplied by": operator.mul, "divided by": operator.truediv}[word]
        try:
            return f"{left} {word} {right}", float(op(left, right))
        except ZeroDivisionError:
            return None
    return None


def _make_check(method: str, target: str, outcome: str, *, expected: str = "",
                observed: str = "", supporting: list[str] | None = None,
                contradicting: list[str] | None = None, details: str = "") -> DeterministicCheck:
    if method not in VERIFICATION_METHODS:
        raise ValueError(method)
    if outcome not in CHECK_OUTCOMES:
        raise ValueError(outcome)
    digest = hashlib.sha256(canonical({"method": method, "target": target, "observed": observed}).encode()).hexdigest()[:10]
    return DeterministicCheck(
        check_id=f"chk-{digest}",
        method=method,
        target=target[:200],
        outcome=outcome,
        expected=str(expected)[:300],
        observed=str(observed)[:300],
        supporting_evidence_ids=list(dict.fromkeys(supporting or [])),
        contradicting_evidence_ids=list(dict.fromkeys(contradicting or [])),
        details=str(details)[:500],
    )


def _tokens(text: str) -> set[str]:
    return {token for token in re.findall(r"[a-z0-9_.-]{3,}", str(text or "").lower())
            if token not in {"the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "not"}}


class DeterministicVerifier:
    """Run programmatic checks over claims and the evidence package."""

    def __init__(self, objective: str, package: EvidencePackage, profile: Any) -> None:
        self.objective = str(objective or "")
        self.package = package
        self.profile = profile
        self.validators = set(getattr(profile, "validators", ()) or ())
        self.calculation = extract_calculation(self.objective)

    def authoritative_calculation_evidence(self) -> dict[str, Any] | None:
        """Produce an authoritative calculation item BEFORE any model runs."""
        if not self.calculation:
            return None
        expression, value = self.calculation
        formatted = f"{value:g}"
        result = value if value.is_integer() else round(value, 6)
        return {
            "reference": f"deterministic/arithmetic/{expression}",
            "content": f"Deterministic recalculation of '{expression}' = {formatted}",
            "metadata": {
                "method": "safe_ast_arithmetic",
                "expression": expression,
                "result": result,
                "exact": formatted,
            },
        }

    def _cited(self, claim: Claim) -> list[EvidenceItem]:
        ids = list(dict.fromkeys(claim.supporting_evidence_ids + claim.contradicting_evidence_ids))
        return [item for cid in ids for item in [self.package.by_id(cid)] if item is not None]

    def run_checks(self, claims: list[Claim]) -> list[DeterministicCheck]:
        checks: list[DeterministicCheck] = []
        valid_ids = self.package.ids()

        # 1. Citation existence — every cited ID must genuinely be in the package.
        for claim in claims:
            bad = list(claim.invalid_citation_ids) + [
                cid for cid in claim.supporting_evidence_ids + claim.contradicting_evidence_ids
                if cid not in valid_ids
            ]
            if bad:
                checks.append(_make_check(
                    "citation_existence", claim.claim_id, "MISMATCH",
                    expected="only evidence IDs from the supplied package",
                    observed=", ".join(sorted(set(bad))),
                    contradicting=sorted(set(bad)),
                    details="Model cited a non-existent evidence ID; citation rejected.",
                ))
            elif claim.supporting_evidence_ids:
                checks.append(_make_check(
                    "citation_existence", claim.claim_id, "MATCH",
                    expected="evidence IDs exist in package",
                    observed=", ".join(claim.supporting_evidence_ids),
                    supporting=claim.supporting_evidence_ids,
                ))

        # 2. Deterministic calculation recomputation overrides model arithmetic.
        if self.calculation and "deterministic_calculation" in self.validators:
            expression, expected = self.calculation
            expected_str = f"{expected:g}"
            calc_ids = [item.evidence_id for item in self.package.items if item.source_type == "deterministic_calculation"]
            checks.append(_make_check(
                "deterministic_calculation", "objective/calculation", "MATCH",
                expected=expected_str, observed=expression,
                supporting=calc_ids,
                details=f"Objective recalculated by bounded AST evaluator: {expression} = {expected_str}.",
            ))
            for claim in claims:
                if claim.numerical_value is None or claim.category in {"RECOMMENDATION", "UNKNOWN", "ASSUMPTION"}:
                    continue
                # Only override claims that actually state an arithmetic result,
                # not unrelated numbers appearing in the same sentence.
                if not re.search(
                    r"\d+(?:\.\d+)?\s*(?:[+\-*/×÷]|\b(?:plus|minus|times|divided by)\b)\s*\d+",
                    claim.statement, re.I,
                ):
                    continue
                match = abs(claim.numerical_value - expected) <= max(1e-6, abs(expected) * 1e-6)
                if match:
                    claim.numerical_value = None  # already agrees; no override needed
                    continue
                claim.numerical_value = expected
                claim.numerical_unit = ""
                claim.compared_to = expression
                claim.verification_method = "deterministic_calculation"
                claim.verification_result = "CONTRADICTED"
                claim.remaining_uncertainty = (
                    f"Deterministic recalculation of '{expression}' gives {expected_str}, "
                    f"contradicting the model's value."
                )
                checks.append(_make_check(
                    "deterministic_calculation", claim.claim_id, "MISMATCH",
                    expected=expected_str, observed=str(claim.statement)[:160],
                    contradicting=calc_ids,
                    details=f"Recomputed {expression} = {expected_str} with a bounded AST evaluator.",
                ))

        # 3. Structured data validation (JSON / XML) on cited evidence.
        if "structured_data_validation" in self.validators:
            for item in self.package.items:
                if item.source_type not in {"user_file", "tool_output", "retrieved_document"}:
                    continue
                snippet = item.content.strip()
                if not (snippet.startswith("{") or snippet.startswith("[") or snippet.startswith("<")):
                    continue
                try:
                    if snippet.startswith("<"):
                        ET.fromstring(snippet)
                    else:
                        json.loads(snippet)
                    outcome = "MATCH"
                    detail = f"{item.source_reference} parses as valid structured data."
                except (ValueError, ET.ParseError) as exc:
                    outcome = "MISMATCH"
                    detail = f"Invalid structured data in {item.source_reference}: {str(exc)[:120]}"
                checks.append(_make_check(
                    "structured_data_validation", item.evidence_id, outcome,
                    expected="parseable JSON/XML", observed=snippet[:100],
                    supporting=[item.evidence_id] if outcome == "MATCH" else [],
                    contradicting=[item.evidence_id] if outcome == "MISMATCH" else [],
                    details=detail,
                ))

        # 4. Programming syntax validation (Python AST only; no execution).
        if "programming_validation" in self.validators:
            for claim in claims:
                snippet = self._extract_code(claim.statement)
                if snippet is None:
                    continue
                try:
                    compile(snippet, "<vortex-claim>", "exec")
                    outcome, detail = "MATCH", "Python syntax check passed (syntax only, not executed)."
                    supporting, contradicting = claim.supporting_evidence_ids, []
                except SyntaxError as exc:
                    outcome, detail = "MISMATCH", f"Python syntax error: {exc.msg} (line {exc.lineno})"
                    supporting, contradicting = [], claim.supporting_evidence_ids + [e.evidence_id for e in self._cited(claim)]
                checks.append(_make_check(
                    "programming_validation", claim.claim_id, outcome,
                    expected="valid Python syntax", observed=snippet[:120],
                    supporting=supporting, contradicting=contradicting, details=detail,
                ))

        # 5. Claim-to-evidence alignment and contradiction detection.
        observed_items = [item for item in self.package.items
                          if item.source_type in {"tool_output", "os_observation", "application_record", "log"}
                          and item.included_in_model_prompt]
        for claim in claims:
            cited = self._cited(claim)
            if claim.category in {"RECOMMENDATION", "UNKNOWN"} or not cited:
                continue
            aligned = [item for item in cited if self._claim_aligned(claim, item)]
            contradicted = [item for item in cited if self._claim_contradicted(claim, item)]
            if contradicted:
                checks.append(_make_check(
                    "system_diagnostic_comparison" if "system_diagnostic_comparison" in self.validators
                    else "evidence_substring",
                    claim.claim_id, "MISMATCH",
                    expected="claim consistent with cited evidence",
                    observed=claim.statement[:180],
                    supporting=[item.evidence_id for item in aligned],
                    contradicting=[item.evidence_id for item in contradicted],
                    details="Claim contradicts actual exit code or observed values in cited evidence.",
                ))
            elif aligned:
                checks.append(_make_check(
                    "evidence_exact_match", claim.claim_id, "MATCH",
                    expected="claim supported by cited evidence",
                    observed=claim.statement[:180],
                    supporting=[item.evidence_id for item in aligned],
                ))
            elif "system_diagnostic_comparison" in self.validators and observed_items:
                # Numeric claim with no citation must still be checked against actual outputs.
                numbers = _NUMBERS_RE.findall(claim.statement)
                if numbers:
                    matches = [item for item in observed_items if any(num in item.content for num in numbers)]
                    if not matches:
                        checks.append(_make_check(
                            "system_diagnostic_comparison", claim.claim_id, "INCONCLUSIVE",
                            expected="numeric claim traceable to an observation",
                            observed=", ".join(numbers[:6]),
                            details="Numeric values were not found in the supplied observations; left unverified.",
                        ))

        # 6. Security claims against actual assessment evidence.
        if "security_result_comparison" in self.validators:
            security_items = [item for item in self.package.items
                              if item.source_type in {"security_assessment", "tool_output"}]
            for claim in claims:
                cves = _CVE_RE.findall(claim.statement)
                ports = _PORT_RE.findall(claim.statement)
                if not (cves or ports or re.search(r"\b(vulnerab|confirmed|exploitable)\b", claim.statement, re.I)):
                    continue
                corpus = "\n".join(item.content for item in security_items).lower()
                if not security_items:
                    outcome, detail = "INCONCLUSIVE", "No actual scan/log evidence supplied; finding cannot be confirmed."
                    supporting = []
                elif cves and not any(cve.lower() in corpus for cve in cves):
                    outcome, detail = "MISMATCH", "Claimed CVE(s) absent from actual assessment evidence."
                    supporting = []
                elif ports and not any(port in corpus for port in ports):
                    outcome, detail = "MISMATCH", "Claimed port(s) absent from actual assessment evidence."
                    supporting = []
                else:
                    outcome = "MATCH" if (cves or ports) else "INCONCLUSIVE"
                    detail = "Claim terms appear in assessment evidence; severity/exploitability still requires reviewed validation." if outcome == "MATCH" else "Assessment text alone does not confirm a vulnerability."
                    supporting = [item.evidence_id for item in security_items]
                checks.append(_make_check(
                    "security_result_comparison", claim.claim_id, outcome,
                    expected="grounded in actual scan/log record",
                    observed=claim.statement[:160],
                    supporting=supporting,
                    contradicting=[item.evidence_id for item in security_items] if outcome == "MISMATCH" else [],
                    details=detail,
                ))

        # 7. Configuration analysis: key=value claims against observed config.
        if "configuration_comparison" in self.validators:
            config_items = [item for item in self.package.items
                            if item.source_type in {"user_file", "tool_output", "log"}]
            for claim in claims:
                pairs = _KV_RE.findall(claim.statement)
                if not pairs:
                    continue
                corpus = "\n".join(item.content for item in config_items)
                absent = [(k, v) for k, v in pairs if f"{k}={v}" not in corpus and f"{k}: {v}" not in corpus]
                checks.append(_make_check(
                    "configuration_comparison", claim.claim_id,
                    "MISMATCH" if absent else "MATCH",
                    expected="configured key/value present in observed configuration",
                    observed=", ".join(f"{k}={v}" for k, v in absent[:4]) or "all matched",
                    contradicting=[item.evidence_id for item in config_items] if absent else [],
                    supporting=[item.evidence_id for item in config_items] if not absent else [],
                ))
        return checks

    @staticmethod
    def _extract_code(statement: str) -> str | None:
        match = re.search(r"```python\s*(.*?)```", statement, re.S)
        if match:
            return match.group(1).strip()
        if re.search(r"\bdef\s+\w+\s*\(|\bimport\s+\w+|\bfor\s+\w+\s+in\b", statement):
            candidate = statement.strip()
            if len(candidate) < 400:
                return candidate
        return None

    @staticmethod
    def _claim_contradicted(claim: Claim, item: EvidenceItem) -> bool:
        exit_claim = _EXIT_RE.search(claim.statement)
        if exit_claim and item.execution_metadata.get("exit_code") is not None:
            try:
                if int(exit_claim.group(1)) != int(item.execution_metadata["exit_code"]):
                    return True
            except (TypeError, ValueError):
                pass
        # Direct negation of a prominent keyword present in the evidence.
        if re.search(r"\b(?:did not|didn't|no|not|zero)\s+[a-z]{4,}\b", claim.statement, re.I):
            keyword_tokens = _tokens(item.content)
            negated = re.findall(r"\b(?:did not|didn't|no|not|zero)\s+([a-z]{4,})\b", claim.statement, re.I)
            if negated and any(word.lower() in keyword_tokens for word in negated):
                return True
        return False

    @staticmethod
    def _claim_aligned(claim: Claim, item: EvidenceItem) -> bool:
        exit_claim = _EXIT_RE.search(claim.statement)
        if exit_claim and item.execution_metadata.get("exit_code") is not None:
            try:
                if int(exit_claim.group(1)) == int(item.execution_metadata["exit_code"]):
                    return True
            except (TypeError, ValueError):
                pass
        numbers = _NUMBERS_RE.findall(claim.statement)
        if numbers and any(num in item.content or num in canonical(item.execution_metadata) for num in numbers):
            return True
        claim_tokens = _tokens(claim.statement)
        evidence_tokens = _tokens(item.content)
        overlap = claim_tokens & evidence_tokens
        return len(overlap) >= max(3, min(6, len(claim_tokens) // 3))
