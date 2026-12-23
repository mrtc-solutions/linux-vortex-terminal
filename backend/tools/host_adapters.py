"""Dedicated typed host-tool adapters with strict per-tool argument schemas.

Replaces permissive generic ``linux.host.tool`` passthrough. Every allowed
host tool declares:
  - a dedicated ``adapter_id`` and deterministic ``risk`` / ``network_class``;
  - an explicit allowlist of safe flags and their value types;
  - an explicit list of forbidden high-risk flags (output writes, proxies,
    scripts, evals, credential spraying, target-list files);
  - maximum positional target count and bounded total argv length.

Discovery in ``hostscan.py`` NEVER grants execution permission. Any tool not
listed here can only be probed with ``--help`` / ``--version`` (via
``linux.host.help``) or run interactively by the operator inside a PTY.
"""
from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_DOMAIN_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+:,-]{0,80}$")
_SAFE_QUERY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _valid_int(raw: str, lo: int, hi: int) -> bool:
    if not raw.isdigit():
        return False
    value = int(raw)
    return lo <= value <= hi


def _valid_url(raw: str) -> str | None:
    if _CONTROL_RE.search(raw) or len(raw) > 512 or any(ch.isspace() for ch in raw) or "\\" in raw or "#" in raw:
        return None
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = parsed.hostname.strip().lower()
    try:
        ipaddress.ip_address(host)
        return raw
    except ValueError:
        if host == "localhost" or _DOMAIN_RE.fullmatch(host):
            return raw
    return None


def _valid_domain(raw: str) -> str | None:
    value = raw.strip().rstrip(".").lower()
    if not value or len(value) > 253 or _CONTROL_RE.search(value):
        return None
    if _DOMAIN_RE.fullmatch(value):
        return value
    return None


def _valid_host(raw: str) -> str | None:
    value = raw.strip().rstrip(".").lower()
    if not value or len(value) > 253 or _CONTROL_RE.search(value):
        return None
    if value == "localhost":
        return value
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    return _valid_domain(value)


def _valid_scoped_file(raw: str, cwd: Path | None) -> str | None:
    """Allow only an existing regular non-symlink file inside ``cwd``."""
    if not raw or _CONTROL_RE.search(raw) or len(raw) > 512:
        return None
    if cwd is None:
        return None
    try:
        base = cwd.resolve(strict=True)
        candidate = (base / raw) if not Path(raw).is_absolute() else Path(raw)
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(base)
        if not resolved.is_file():
            return None
        return str(resolved)
    except (OSError, ValueError):
        return None


# Schema entries:
#   flags: mapping flag -> None (boolean flag) or validator spec dict
#     - {"type": "int", "min": lo, "max": hi}
#     - {"type": "enum", "values": set[str]}
#     - {"type": "url"}  -> recorded in targets
#     - {"type": "domain"} -> recorded in targets
#     - {"type": "host"} -> recorded in targets
#     - {"type": "enum_csv", "values": set[str]}
#     - {"type": "query_token"}
#   positional: None | "url" | "url_or_host" | "host" | "file" | "query_tokens"
#   max_positional: int
#   required_target: bool (if True, at least one target flag or positional target is required)
#   required_prefix: tuple[str, ...] (e.g. ("audit", "system") for lynis)
#   forbidden_flags: frozenset[str] (explicit deny message)
TYPED_HOST_ADAPTERS: dict[str, dict[str, Any]] = {
    "wpscan": {
        "adapter_id": "security.wpscan.audit",
        "family": "authorized-assessment",
        "risk": "high",
        "network_class": "outbound-read",
        "requires_engagement": True,
        "max_args": 14,
        "required_target": True,
        "positional": None,
        "max_positional": 0,
        "flags": {
            "--url": {"type": "url", "target": True},
            "--enumerate": {"type": "enum_csv", "values": {"vp", "ap", "vt", "at", "tt", "cb", "dbe", "u"}},
            "--max-threads": {"type": "int", "min": 1, "max": 5},
            "--request-timeout": {"type": "int", "min": 1, "max": 30},
            "--no-banner": None,
            "--no-update": None,
        },
        "forbidden_flags": frozenset({"-o", "--output", "--proxy", "--passwords", "--usernames", "--force", "--disable-tls-checks", "--api-token", "--headers", "--cookie-string"}),
        "explanation": "Run bounded WordPress assessment (wpscan) against one scoped URL using typed schema validation.",
    },
    "whatweb": {
        "adapter_id": "security.whatweb.fingerprint",
        "family": "authorized-assessment",
        "risk": "high",
        "network_class": "outbound-read",
        "requires_engagement": True,
        "max_args": 10,
        "required_target": True,
        "positional": "url_or_host",
        "max_positional": 1,
        "flags": {
            "--aggression": {"type": "enum", "values": {"1"}},
            "-a": {"type": "enum", "values": {"1"}},
            "--color=never": None,
            "--no-errors": None,
            "--max-threads": {"type": "int", "min": 1, "max": 5},
        },
        "forbidden_flags": frozenset({"--log-verbose", "--log-json", "--log-xml", "--log-brief", "--log-sql", "--proxy", "--input-file", "-i", "--header", "-H", "--cookie", "-c"}),
        "explanation": "Run passive web fingerprinting (whatweb -a 1) against one scoped target.",
    },
    "wafw00f": {
        "adapter_id": "security.wafw00f.detect",
        "family": "authorized-assessment",
        "risk": "high",
        "network_class": "outbound-read",
        "requires_engagement": True,
        "max_args": 8,
        "required_target": True,
        "positional": "url",
        "max_positional": 1,
        "flags": {
            "--no-colors": None,
            "--timeout": {"type": "int", "min": 1, "max": 30},
        },
        "forbidden_flags": frozenset({"-o", "--output", "-i", "--input-file", "-p", "--proxy", "-H", "--headers", "-a", "--findall"}),
        "explanation": "Detect web application firewall signatures (wafw00f) on one scoped URL.",
    },
    "httpx": {
        "adapter_id": "security.httpx.probe",
        "family": "authorized-http",
        "risk": "high",
        "network_class": "outbound-read",
        "requires_engagement": True,
        "max_args": 16,
        "required_target": True,
        "positional": None,
        "max_positional": 0,
        "flags": {
            "-u": {"type": "url", "target": True},
            "-status-code": None,
            "-title": None,
            "-tech-detect": None,
            "-silent": None,
            "-no-color": None,
            "-timeout": {"type": "int", "min": 1, "max": 30},
            "-retries": {"type": "int", "min": 0, "max": 2},
            "-rate-limit": {"type": "int", "min": 1, "max": 10},
        },
        "forbidden_flags": frozenset({"-l", "--list", "-o", "--output", "-sr", "-srd", "-proxy", "-http-proxy", "-H", "-header", "-x", "-body", "-follow-redirects", "-fr"}),
        "explanation": "Probe one scoped HTTP/HTTPS URL (httpx) with bounded rate limiting and no redirects.",
    },
    "subfinder": {
        "adapter_id": "security.subfinder.passive",
        "family": "passive-osint",
        "risk": "high",
        "network_class": "outbound-read",
        "requires_engagement": True,
        "max_args": 12,
        "required_target": True,
        "positional": None,
        "max_positional": 0,
        "flags": {
            "-d": {"type": "domain", "target": True},
            "-silent": None,
            "-no-color": None,
            "-timeout": {"type": "int", "min": 1, "max": 30},
            "-max-time": {"type": "int", "min": 1, "max": 5},
        },
        "forbidden_flags": frozenset({"-dL", "-o", "-oD", "-oJ", "-rL", "-pc", "-config", "-proxy"}),
        "explanation": "Run passive subdomain discovery (subfinder) for one scoped domain.",
    },
    "dnsrecon": {
        "adapter_id": "security.dnsrecon.enum",
        "family": "passive-osint",
        "risk": "high",
        "network_class": "outbound-read",
        "requires_engagement": True,
        "max_args": 10,
        "required_target": True,
        "positional": None,
        "max_positional": 0,
        "flags": {
            "-d": {"type": "domain", "target": True},
            "-t": {"type": "enum", "values": {"std"}},
            "--lifetime": {"type": "int", "min": 1, "max": 15},
        },
        "forbidden_flags": frozenset({"-D", "-x", "-j", "-c", "-f", "--xml", "--json", "--csv", "-n", "--name_server", "-r", "--range"}),
        "explanation": "Run standard DNS enumeration (dnsrecon -t std) for one scoped domain.",
    },
    "ssh-audit": {
        "adapter_id": "security.ssh_audit.check",
        "family": "hardening",
        "risk": "high",
        "network_class": "outbound-read",
        "requires_engagement": True,
        "max_args": 10,
        "required_target": True,
        "positional": "host",
        "max_positional": 1,
        "flags": {
            "-j": None,
            "--json": None,
            "-n": None,
            "--no-colors": None,
            "-l": {"type": "enum", "values": {"info", "warn", "fail"}},
            "-p": {"type": "int", "min": 1, "max": 65535},
        },
        "forbidden_flags": frozenset({"-T", "--targets", "-P", "--policy", "-M", "--make-policy", "-g", "--gen-policy"}),
        "explanation": "Audit SSH cipher/KEX configuration (ssh-audit) against one scoped host.",
    },
    "lynis": {
        "adapter_id": "linux.hardening.lynis",
        "family": "hardening",
        "risk": "low",
        "network_class": "no-network",
        "requires_engagement": False,
        "max_args": 8,
        "required_prefix": ("audit", "system"),
        "required_target": False,
        "positional": None,
        "max_positional": 0,
        "flags": {
            "--quick": None,
            "--no-colors": None,
            "--quiet": None,
            "--no-log": None,
        },
        "forbidden_flags": frozenset({"--upload", "--cronjob", "--profile", "--logfile", "--report-file", "--pentest", "--forensics", "--plugin-dir"}),
        "explanation": "Run read-only local hardening audit (lynis audit system).",
    },
    "chkrootkit": {
        "adapter_id": "linux.hardening.chkrootkit",
        "family": "hardening",
        "risk": "low",
        "network_class": "no-network",
        "requires_engagement": False,
        "max_args": 6,
        "required_target": False,
        "positional": None,
        "max_positional": 0,
        "flags": {
            "-q": None,
            "-x": None,
        },
        "forbidden_flags": frozenset({"-r", "-p", "-n", "-s"}),
        "explanation": "Run local read-only rootkit indicator check (chkrootkit).",
    },
    "searchsploit": {
        "adapter_id": "analysis.searchsploit.query",
        "family": "analysis",
        "risk": "low",
        "network_class": "no-network",
        "requires_engagement": False,
        "max_args": 10,
        "required_target": False,
        "positional": "query_tokens",
        "max_positional": 6,
        "flags": {
            "--json": None,
            "-t": None,
            "--title": None,
            "--strict": None,
            "--exact": None,
        },
        "forbidden_flags": frozenset({"-m", "--mirror", "-u", "--update", "-x", "--examine", "-p", "--path", "-w", "--www"}),
        "explanation": "Query local Exploit-DB index (searchsploit) without mirroring or updating.",
    },
    "exiftool": {
        "adapter_id": "forensics.exiftool.inspect",
        "family": "forensics",
        "risk": "low",
        "network_class": "no-network",
        "requires_engagement": False,
        "max_args": 8,
        "required_target": True,
        "positional": "file",
        "max_positional": 1,
        "flags": {
            "-json": None,
            "-s": None,
            "-a": None,
            "-G1": None,
        },
        "forbidden_flags": frozenset({"-o", "-W", "-tagsFromFile", "-overwrite_original", "-overwrite_original_in_place", "-r", "-ext", "-execute", "-config", "-@"}),
        "explanation": "Read metadata from one regular non-symlink file inside cwd (exiftool).",
    },
    "strings": {
        "adapter_id": "forensics.strings.inspect",
        "family": "forensics",
        "risk": "low",
        "network_class": "no-network",
        "requires_engagement": False,
        "max_args": 8,
        "required_target": True,
        "positional": "file",
        "max_positional": 1,
        "flags": {
            "-n": {"type": "int", "min": 4, "max": 64},
            "-t": {"type": "enum", "values": {"d", "o", "x"}},
        },
        "forbidden_flags": frozenset({"-f", "--print-file-name", "-T", "--target", "@"}),
        "explanation": "Extract printable strings from one regular non-symlink file inside cwd.",
    },
    "objdump": {
        "adapter_id": "forensics.objdump.inspect",
        "family": "reverse-engineering",
        "risk": "low",
        "network_class": "no-network",
        "requires_engagement": False,
        "max_args": 10,
        "required_target": True,
        "positional": "file",
        "max_positional": 1,
        "flags": {
            "-h": None,
            "-f": None,
            "-p": None,
            "-t": None,
            "-T": None,
            "-d": None,
            "--no-show-raw-insn": None,
        },
        "forbidden_flags": frozenset({"-S", "--source", "-I", "--include", "-D", "--disassemble-all", "-W"}),
        "explanation": "Inspect ELF headers/symbols/disassembly of one regular non-symlink file inside cwd.",
    },
}


def has_typed_adapter(tool: str) -> bool:
    return tool in TYPED_HOST_ADAPTERS


def adapter_id_for(tool: str) -> str | None:
    entry = TYPED_HOST_ADAPTERS.get(tool)
    return str(entry["adapter_id"]) if entry else None


def validate_and_build_host_adapter(
    tool: str,
    extra_args: list[str],
    *,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Validate ``extra_args`` strictly against ``TYPED_HOST_ADAPTERS[tool]``.

    Returns ``{"ok": True, "argv": [...], "adapter_id": ..., "targets": [...], ...}``
    or ``{"ok": False, "reason": "..."}``. Never passes unvalidated flags.
    """
    schema = TYPED_HOST_ADAPTERS.get(tool)
    if not schema:
        return {
            "ok": False,
            "reason": (
                f"No reviewed typed adapter exists for '{tool}'. "
                "Generic unvalidated host-tool execution is disabled; use --help/--version or a PTY session."
            ),
        }

    if len(extra_args) + 1 > int(schema.get("max_args", 12)):
        return {"ok": False, "reason": f"Too many arguments for typed adapter {schema['adapter_id']}."}

    prefix = tuple(schema.get("required_prefix") or ())
    args = list(extra_args)
    if prefix:
        if tuple(args[: len(prefix)]) != prefix:
            return {
                "ok": False,
                "reason": f"{tool} requires the reviewed subcommand prefix '{' '.join(prefix)}'.",
            }
        args = args[len(prefix):]

    flags_schema: dict[str, Any] = schema.get("flags") or {}
    forbidden: frozenset[str] = schema.get("forbidden_flags") or frozenset()
    positional_kind = schema.get("positional")
    max_pos = int(schema.get("max_positional", 0))

    out_argv: list[str] = [tool, *prefix]
    targets: list[str] = []
    positionals: list[str] = []
    i = 0
    while i < len(args):
        token = args[i]
        if not isinstance(token, str) or _CONTROL_RE.search(token) or len(token) > 512:
            return {"ok": False, "reason": f"Invalid argument token rejected for {tool}."}
        if token.startswith("@"):
            return {"ok": False, "reason": f"Response-file argument '{token}' is forbidden for {tool}."}
        # Split --flag=value for allowlist/forbidden checking.
        if token.startswith("-") and "=" in token and token not in flags_schema:
            flag_name, inline_val = token.split("=", 1)
            has_inline = True
        else:
            flag_name, inline_val, has_inline = token, None, False

        if flag_name in forbidden or (tool == "exiftool" and token.startswith("-") and "=" in token):
            return {"ok": False, "reason": f"Flag '{flag_name}' is forbidden by typed adapter {schema['adapter_id']}."}

        if flag_name in flags_schema:
            spec = flags_schema[flag_name]
            if spec is None:
                if has_inline:
                    return {"ok": False, "reason": f"Flag '{flag_name}' does not accept a value for {tool}."}
                out_argv.append(flag_name)
                i += 1
                continue
            if has_inline:
                raw_val = inline_val or ""
                i += 1
            else:
                if i + 1 >= len(args):
                    return {"ok": False, "reason": f"Flag '{flag_name}' requires a value for {tool}."}
                raw_val = args[i + 1]
                i += 2
            if not isinstance(raw_val, str) or _CONTROL_RE.search(raw_val) or len(raw_val) > 512:
                return {"ok": False, "reason": f"Invalid value for flag '{flag_name}'."}
            vtype = spec.get("type")
            if vtype == "int":
                if not _valid_int(raw_val, int(spec["min"]), int(spec["max"])):
                    return {"ok": False, "reason": f"Flag '{flag_name}' expects an integer in [{spec['min']}, {spec['max']}]."}
                validated = raw_val
            elif vtype == "enum":
                if raw_val not in spec["values"]:
                    return {"ok": False, "reason": f"Flag '{flag_name}' value must be one of {sorted(spec['values'])}."}
                validated = raw_val
            elif vtype == "enum_csv":
                parts = [p.strip() for p in raw_val.split(",") if p.strip()]
                if not parts or any(p not in spec["values"] for p in parts):
                    return {"ok": False, "reason": f"Flag '{flag_name}' entries must be drawn from {sorted(spec['values'])}."}
                validated = ",".join(parts)
            elif vtype == "url":
                validated = _valid_url(raw_val)
                if not validated:
                    return {"ok": False, "reason": f"Flag '{flag_name}' requires a valid http(s) URL without credentials."}
            elif vtype == "domain":
                validated = _valid_domain(raw_val)
                if not validated:
                    return {"ok": False, "reason": f"Flag '{flag_name}' requires a valid domain name."}
            elif vtype == "host":
                validated = _valid_host(raw_val)
                if not validated:
                    return {"ok": False, "reason": f"Flag '{flag_name}' requires a valid hostname or IP address."}
            else:
                return {"ok": False, "reason": f"Unsupported schema validator for '{flag_name}'."}
            if spec.get("target"):
                if targets:
                    return {"ok": False, "reason": f"Typed adapter {schema['adapter_id']} accepts only one target."}
                targets.append(validated)
            out_argv.extend([flag_name, validated])
            continue

        if token.startswith("-"):
            return {"ok": False, "reason": f"Flag '{flag_name}' is not allowlisted for typed adapter {schema['adapter_id']}."}

        # Positional argument validation.
        if positional_kind is None or len(positionals) >= max_pos:
            return {"ok": False, "reason": f"Unexpected positional argument '{token}' for typed adapter {schema['adapter_id']}."}
        if positional_kind == "url":
            val = _valid_url(token)
            if not val:
                return {"ok": False, "reason": f"{tool} expects a valid http(s) URL target."}
            targets.append(val)
            positionals.append(val)
            out_argv.append(val)
        elif positional_kind == "url_or_host":
            val = _valid_url(token) or _valid_host(token)
            if not val:
                return {"ok": False, "reason": f"{tool} expects a valid http(s) URL or hostname target."}
            targets.append(val)
            positionals.append(val)
            out_argv.append(val)
        elif positional_kind == "host":
            val = _valid_host(token)
            if not val:
                return {"ok": False, "reason": f"{tool} expects a valid hostname or IP target."}
            targets.append(val)
            positionals.append(val)
            out_argv.append(val)
        elif positional_kind == "file":
            val = _valid_scoped_file(token, cwd)
            if not val:
                return {"ok": False, "reason": f"{tool} requires an existing regular non-symlink file inside the current working directory."}
            positionals.append(val)
            out_argv.append(val)
        elif positional_kind == "query_tokens":
            if not _SAFE_QUERY_RE.fullmatch(token):
                return {"ok": False, "reason": f"Query token '{token}' contains disallowed characters for {tool}."}
            positionals.append(token)
            out_argv.append(token)
        else:
            return {"ok": False, "reason": f"Unexpected positional argument for {tool}."}
        i += 1

    if schema.get("required_target") and not targets and not (positional_kind == "file" and positionals):
        return {"ok": False, "reason": f"Typed adapter {schema['adapter_id']} requires an explicit target."}
    if positional_kind == "query_tokens" and not positionals:
        return {"ok": False, "reason": f"Typed adapter {schema['adapter_id']} requires at least one search term."}

    return {
        "ok": True,
        "argv": out_argv,
        "adapter_id": schema["adapter_id"],
        "family": schema["family"],
        "risk": schema["risk"],
        "network_class": schema["network_class"],
        "requires_engagement": bool(schema["requires_engagement"]),
        "targets": targets,
        "explanation": schema["explanation"],
        "schema_validated": True,
    }
