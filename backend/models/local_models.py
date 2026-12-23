"""Definitions for the eight orchestrated Ollama models. Pure data, no I/O.

``intended`` is what a model was *chosen* for. It never grants routing: only a
recorded benchmark (see ``local_registry``) can mark a capability validated,
and only the operator can then approve the model for routing.

Tags are exact identities. ``qwen2.5:0.5b`` is not a substitute for
``qwen2.5:3b`` even though both belong to the ``qwen2.5`` family, so family
matching elsewhere must never resolve to one of these models by accident.
"""
from __future__ import annotations

import re
from typing import Any

# host/namespace/model:tag, namespace/model:tag, or model:tag.
MODEL_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*){0,2}(?::[A-Za-z0-9._-]+)?$")
MAX_MODEL_NAME = 160

CAPABILITIES: dict[str, str] = {
    "general": "General reasoning and explanation",
    "classification": "Assigning one label from a fixed list",
    "summarization": "Condensing supplied text without adding facts",
    "coding": "Reading and writing code",
    "security_coding": "Recognising vulnerable code",
    "security_analysis": "Structured findings from security evidence",
    "ids_risk": "Risk rating for network/IDS events",
}

# Capabilities whose tasks need a validated specialist, never a generic model.
SPECIALIST_CAPABILITIES = ("coding", "security_coding", "security_analysis", "ids_risk")
# These judge evidence, so they return findings. Written code is plain text.
FINDINGS_CAPABILITIES = SPECIALIST_CAPABILITIES[1:]

SPECIALIST_SETTINGS = {
    "coding": "local_ai_specialist_coding",
    "security_coding": "local_ai_specialist_security_coding",
    "security_analysis": "local_ai_specialist_security_analysis",
    "ids_risk": "local_ai_specialist_ids",
}

# ``disk_gb`` is a deliberately generous pre-download estimate used only for
# the disk check. Ollama reports the real size once a model is installed.
LOCAL_MODELS: dict[str, dict[str, Any]] = {
    "qwen3:0.6b": {
        "label": "Qwen3 0.6B", "purpose": "General reasoning and task classification",
        "intended": ("general", "classification", "summarization"), "disk_gb": 0.6},
    "qwen2.5:0.5b": {
        "label": "Qwen2.5 0.5B", "purpose": "Lightweight general model",
        "intended": ("general", "classification", "summarization"), "disk_gb": 0.5},
    "gemma3:270m": {
        "label": "Gemma 3 270M", "purpose": "Minimal-resource fallback",
        "intended": ("general", "classification"), "disk_gb": 0.4},
    "smollm2:360m": {
        "label": "SmolLM2 360M", "purpose": "Summarisation",
        "intended": ("summarization", "general"), "disk_gb": 0.8},
    "qwen2.5-coder:0.5b": {
        "label": "Qwen2.5-Coder 0.5B", "purpose": "Coding",
        "intended": ("coding", "security_coding"), "disk_gb": 0.6},
    "hf.co/Nitishsharma9/CyberCoder-0.5B:latest": {
        "label": "CyberCoder 0.5B", "purpose": "Security coding",
        "intended": ("security_coding", "coding"), "disk_gb": 1.2},
    "FableForge-AI/nexus-security:latest": {
        "label": "Nexus Security", "purpose": "Security analysis",
        "intended": ("security_analysis", "security_coding"), "disk_gb": 5.0},
    "stratosphere/qwen2.5-1.5b-slips-immune-risk:latest": {
        "label": "Slips Immune Risk (Qwen2.5 1.5B)", "purpose": "IDS event risk analysis",
        "intended": ("ids_risk", "security_analysis"), "disk_gb": 3.5},
}


def canonical_name(name: str) -> str | None:
    """Return the registry tag for ``name`` (Ollama may vary the case)."""
    wanted = str(name or "").strip().lower()
    if wanted and ":" not in wanted.rsplit("/", 1)[-1]:
        wanted += ":latest"
    return next((tag for tag in LOCAL_MODELS if tag.lower() == wanted), None)


def is_managed(name: str) -> bool:
    return canonical_name(name) is not None
