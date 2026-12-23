"""Credential slots for cloud AI providers and secure secret redaction.

Keys are read from the process environment and, when present, from local
``.env`` files (repository root and the Vortex config directory). Values are
NEVER logged, never returned by any API payload, and never sent to the
renderer. Outward-facing endpoints report only ``configured: true|false``.

Secret Redaction:
All secrets, auth tokens, passwords, private keys, and API credentials are
automatically redacted from text before transmission to cloud providers
or display in error logs.
"""
from __future__ import annotations

import os
import re
import stat
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

# Only names matching this pattern are ever read from .env files.
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{1,63})\s*=\s*(.*?)\s*$")

KNOWN_KEY_SLOTS = (
    "GEMINI_API_KEY_1",
    "GEMINI_API_KEY_2",
    "GEMINI_API_KEY_3",
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
    "NVIDIA_NIM_API_KEY",
    "MODELSCOPE_API_KEY",
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
    "OPENCODE_API_KEY",
    "LLM7_API_KEY",
    "OLLAMA_CLOUD_API_KEY",
    "MISTRAL_API_KEY",
    "KILO_API_KEY",
    "OVHCLOUD_API_KEY",
    "COHERE_API_KEY",
    "AION_API_KEY",
    "HUGGINGFACE_API_KEY",
    "ZAI_API_KEY",
    "CEREBRAS_API_KEY",
    "AGNES_API_KEY",
    "ALIBABA_API_KEY",
    "SAMBANOVA_API_KEY",
    "SILICONFLOW_API_KEY",
    "XAI_API_KEY",
    "CHUTES_API_KEY",
    "GLHF_API_KEY",
    "AI21_API_KEY",
    "DEEPSEEK_API_KEY",
    "NSCALE_API_KEY",
    "NEBIUS_API_KEY",
    "CLINE_API_KEY",
    "SCALEWAY_API_KEY",
    "TENCENT_API_KEY",
    "ARLI_API_KEY",
    "POLLINATIONS_API_KEY",
)

_CACHE: dict[str, Any] = {"at": 0.0, "values": {}}
_CACHE_TTL_SECONDS = 10.0


def _config_root() -> Path | None:
    try:
        try:
            from vortex_backend import config_root  # type: ignore
        except ImportError:
            from backend.vortex_backend import config_root  # type: ignore
        return config_root()
    except Exception:
        return None


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return values
    try:
        details = os.fstat(fd)
        if not stat.S_ISREG(details.st_mode):
            return values
        if details.st_uid != os.geteuid():
            sys.stderr.write(f"[vortex-keys] ignoring {path.name}: file is not owned by the current user\n")
            return values
        if stat.S_IMODE(details.st_mode) & 0o077:
            sys.stderr.write(f"[vortex-keys] ignoring {path.name}: permissions must be owner-only (0600)\n")
            return values
        raw_bytes = b""
        limit = 64 * 1024
        while len(raw_bytes) < limit:
            chunk = os.read(fd, min(8192, limit - len(raw_bytes)))
            if not chunk:
                break
            raw_bytes += chunk
    except OSError:
        return values
    finally:
        os.close(fd)
    raw = raw_bytes.decode("utf-8", errors="replace")
    for line in raw.splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if not match:
            continue
        name, value = match.group(1), match.group(2)
        if value[:1] in {'"', "'"} and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        if name and value:
            values[name] = value[:512]
    return values


def _load_values() -> dict[str, str]:
    now = time.monotonic()
    if (now - float(_CACHE.get("at") or 0.0)) < _CACHE_TTL_SECONDS and _CACHE.get("values"):
        return dict(_CACHE["values"])
    values: dict[str, str] = {}
    candidates: list[Path] = []
    override = os.environ.get("VORTEX_ENV_FILE")
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(_repo_root() / ".env")
    root = _config_root()
    if root is not None:
        candidates.append(root / ".env")
    for path in candidates:
        for name, value in _parse_env_file(path).items():
            values.setdefault(name, value)
    # Real environment variables always win over .env files.
    for name in KNOWN_KEY_SLOTS:
        env_value = os.environ.get(name)
        if env_value:
            values[name] = env_value[:512]
    _CACHE.update({"at": now, "values": dict(values)})
    return values


def invalidate_cache() -> None:
    _CACHE.update({"at": 0.0, "values": {}})


def get_key(slot: str) -> str | None:
    """Return the secret for a slot, or None. Never log the return value."""
    if not slot:
        return None
    value = _load_values().get(str(slot))
    return value or None


def has_key(slot: str) -> bool:
    return bool(get_key(slot))


def configured_slots() -> dict[str, bool]:
    """Presence map only — values are never included."""
    values = _load_values()
    return {name: bool(values.get(name)) for name in KNOWN_KEY_SLOTS}


def _extra_redaction_values() -> list[str]:
    extras: list[str] = []
    sidecar_tok = os.environ.get("VORTEX_SIDECAR_TOKEN")
    if sidecar_tok and len(sidecar_tok) >= 8:
        extras.append(sidecar_tok)
    try:
        try:
            from .. import secretstore as _secretstore
        except ImportError:
            try:
                from backend import secretstore as _secretstore  # type: ignore
            except ImportError:
                import secretstore as _secretstore  # type: ignore
        extras.extend(_secretstore._loaded_values_internal())
    except Exception:
        pass
    return extras


def redact_secrets(text: str) -> str:
    """Strip any configured secret value, token, key pattern, password, cookie,
    JWT, or private key out of text before transmission, auditing, or display."""
    out = str(text or "")
    if not out:
        return ""
    # 1. Exact and URL-encoded matches of all loaded provider/local/sidecar secrets
    secret_values = list(_load_values().values()) + _extra_redaction_values()
    for value in secret_values:
        if value and len(value) >= 8:
            if value in out:
                out = out.replace(value, "[REDACTED_SECRET]")
            encoded = urllib.parse.quote(value, safe="")
            if encoded != value and encoded in out:
                out = out.replace(encoded, "[REDACTED_SECRET]")

    # 2. Authorization / session headers and cookies
    out = re.sub(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", r"\1[REDACTED_TOKEN]", out)
    out = re.sub(r"(?i)\b(Basic\s+)[A-Za-z0-9+/=]{8,}", r"\1[REDACTED_AUTH]", out)
    out = re.sub(r"(?i)\b(Token\s+)[A-Za-z0-9._~+/=-]{8,}", r"\1[REDACTED_TOKEN]", out)
    out = re.sub(r"(?i)((?:X-Vortex-Token|X-API-Key|Set-Cookie|Cookie)\s*[:=]\s*)[^\r\n]+", r"\1[REDACTED]", out)

    # 3. Query string key patterns
    out = re.sub(r"([?&](?:key|api_key|apikey|token|secret|password|access_token)=)[^&\s]+", r"\1[REDACTED]", out, flags=re.IGNORECASE)

    # 4. JSON / header key-value patterns
    out = re.sub(r'(["\']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|auth[_-]?token|client[_-]?secret)["\']?\s*[:=]\s*["\'])[^"\']+(["\'])',
                 r'\1[REDACTED]\2', out, flags=re.IGNORECASE)

    # 5. JWT tokens (compact JWS/JWE 3-part base64url)
    out = re.sub(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "[REDACTED_JWT]", out)

    # 6. Common provider API key prefixes (OpenAI, Anthropic, NVIDIA, Groq, Google, GitHub, HF, AWS, Slack)
    out = re.sub(r"\b(sk-ant-[A-Za-z0-9_-]{20,})\b", "[REDACTED_ANTHROPIC_KEY]", out)
    out = re.sub(r"\b(sk-[A-Za-z0-9_-]{20,})\b", "[REDACTED_API_KEY]", out)
    out = re.sub(r"\b(nvapi-[A-Za-z0-9_-]{20,})\b", "[REDACTED_NVIDIA_KEY]", out)
    out = re.sub(r"\b(gsk_[A-Za-z0-9_-]{20,})\b", "[REDACTED_GROQ_KEY]", out)
    out = re.sub(r"\b(AIzaSy[A-Za-z0-9_-]{30,})\b", "[REDACTED_GOOGLE_KEY]", out)
    out = re.sub(r"\b(github_pat_[A-Za-z0-9_]{22,})\b", "[REDACTED_GITHUB_TOKEN]", out)
    out = re.sub(r"\b(gh[pousr]_[A-Za-z0-9]{20,})\b", "[REDACTED_GITHUB_TOKEN]", out)
    out = re.sub(r"\b(hf_[A-Za-z0-9]{20,})\b", "[REDACTED_HF_TOKEN]", out)
    out = re.sub(r"\b(AKIA[0-9A-Z]{16})\b", "[REDACTED_AWS_KEY]", out)
    out = re.sub(r"\b(xox[baprs]-[A-Za-z0-9-]{16,})\b", "[REDACTED_SLACK_TOKEN]", out)

    # 7. SSH, RSA, ECDSA, OpenSSH, and encrypted PEM private keys
    out = re.sub(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----.*?-----END [A-Z0-9 ]+PRIVATE KEY-----",
                 "[REDACTED_PRIVATE_KEY]", out, flags=re.DOTALL)

    return out
