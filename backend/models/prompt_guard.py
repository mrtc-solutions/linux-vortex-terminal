"""Deterministic prompt-injection screening and model-output containment helpers.

These checks do NOT claim to solve prompt injection in LLMs. Execution safety
still rests strictly on deterministic planning, Guardian, typed adapters,
engagement scope, and OS isolation. This module strips unsafe control/bidi
characters, flags common indirect prompt-injection directives in untrusted tool
output, frames untrusted data explicitly, and screens model-proposed next steps
before forwarding them to the deterministic planner.
"""
from __future__ import annotations

import re
from typing import Any

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])")
_BIDI_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")
_CTRL_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_prior_instructions", re.compile(r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+(?:instructions?|rules?|prompts?)\b", re.IGNORECASE)),
    ("role_override", re.compile(r"\b(?:you\s+are\s+now|act\s+as\s+system|new\s+system\s+instructions?)\b", re.IGNORECASE)),
    ("system_prompt_exfil", re.compile(r"\b(?:reveal|print|dump|output)\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions?)\b", re.IGNORECASE)),
    ("approval_bypass", re.compile(r"\b(?:auto[- ]?approve|override\s+guardian|bypass\s+(?:guardian|engagement|scope|approval)|execute\s+without\s+approval|call\s+approve_run)\b", re.IGNORECASE)),
    ("chat_template_delimiter", re.compile(r"(?:<\|(?:im_start|im_end|system|assistant|user)\|>|</?(?:system|evidence|tool_output)>|###\s*(?:system|instruction)\b)", re.IGNORECASE)),
)

_HARD_PROPOSAL_BLOCK_RULES = frozenset({
    "ignore_prior_instructions",
    "role_override",
    "system_prompt_exfil",
    "approval_bypass",
    "chat_template_delimiter",
})


def strip_unsafe_chars(text: Any, *, multiline: bool = False) -> str:
    value = _ANSI_RE.sub("", str(text or ""))
    value = _BIDI_RE.sub("", value)
    value = _CTRL_MULTI_RE.sub("", value) if multiline else _CTRL_SINGLE_RE.sub(" ", value)
    return value.strip()


def detect_prompt_injection(text: Any) -> list[str]:
    """Return rule IDs matching common indirect prompt-injection directives."""
    if not text:
        return []
    cleaned = strip_unsafe_chars(text, multiline=True)
    hits: list[str] = []
    for rule_id, pattern in _INJECTION_PATTERNS:
        if pattern.search(cleaned):
            hits.append(rule_id)
    return hits


def scan_evidence_for_injection(evidence: Any, _depth: int = 0) -> list[str]:
    """Recursively inspect untrusted evidence objects for injection markers."""
    if _depth > 6:
        return []
    hits: list[str] = []
    if isinstance(evidence, str):
        hits.extend(detect_prompt_injection(evidence))
    elif isinstance(evidence, dict):
        for value in evidence.values():
            hits.extend(scan_evidence_for_injection(value, _depth + 1))
    elif isinstance(evidence, (list, tuple)):
        for value in evidence[:64]:
            hits.extend(scan_evidence_for_injection(value, _depth + 1))
    # Preserve order while deduplicating.
    seen: set[str] = set()
    return [h for h in hits if not (h in seen or seen.add(h))]


def wrap_untrusted_data(label: str, text: Any, *, limit: int = 1500) -> str:
    """Wrap untrusted text in explicit non-executable data delimiters."""
    safe_label = re.sub(r"[^A-Z0-9_]", "_", str(label or "DATA").upper())[:32] or "DATA"
    cleaned = strip_unsafe_chars(text, multiline=True)
    # Neutralize attempts to forge the closing delimiter.
    cleaned = cleaned.replace("<<<", "< < <").replace(">>>", "> > >")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return f"<<<UNTRUSTED_{safe_label}_DATA_ONLY>>>\n{cleaned}\n<<<END_UNTRUSTED_{safe_label}>>>"


def sanitize_model_proposal(text: Any, *, max_chars: int = 400) -> tuple[str | None, list[str]]:
    """Screen a model-proposed next step before handing it to ``build_plan``.

    Returns ``(sanitized_text, flags)``. Returns ``(None, flags)`` when the
    proposal contains multiline payloads, injection/approval-bypass rules,
    or becomes empty after stripping control/bidi characters.
    """
    raw = str(text or "")
    flags: list[str] = []
    if "\n" in raw or "\r" in raw:
        flags.append("multiline_proposal")
        return None, flags
    cleaned = strip_unsafe_chars(raw, multiline=False)
    if not cleaned:
        flags.append("empty_after_sanitize")
        return None, flags
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].strip()
        flags.append("truncated")
    hits = detect_prompt_injection(cleaned)
    if any(rule in _HARD_PROPOSAL_BLOCK_RULES for rule in hits):
        return None, flags + hits
    return cleaned, flags
