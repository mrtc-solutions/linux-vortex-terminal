"""Live missing-dependency inventory and operator-controlled install proposals.

Vortex Terminal never silently installs software and never captures a sudo password.
Debian/Kali packages can become a reviewed apt plan. Third-party agents stay
proposal-only until the operator installs them outside Vortex Terminal.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

try:
    from .fileio import read_owner_text
except ImportError:  # pragma: no cover - direct module import
    from fileio import read_owner_text  # type: ignore

# Distro package names for tools Vortex Terminal can actually plan through linux.packages.apt.
APT_PACKAGES: dict[str, str] = {
    "nmap": "nmap",
    "curl": "curl",
    "ping": "iputils-ping",
    "git": "git",
    "docker": "docker.io",
    "podman": "podman",
    "nikto": "nikto",
    "gobuster": "gobuster",
    "sqlmap": "sqlmap",
    "john": "john",
    "hashcat": "hashcat",
    "tshark": "tshark",
    "tcpdump": "tcpdump",
    "gcc": "gcc",
    "python3": "python3",
    "ssh": "openssh-client",
    "ffuf": "ffuf",
    "amass": "amass",
    "msfconsole": "metasploit-framework",
    "nuclei": "nuclei",
    "lscpu": "util-linux",
    "systemctl": "systemd",
    "journalctl": "systemd",
    "ss": "iproute2",
    "ip": "iproute2",
    "df": "coreutils",
    "du": "coreutils",
    "ls": "coreutils",
    "cat": "coreutils",
    "date": "coreutils",
    "whoami": "coreutils",
    "id": "coreutils",
    "pwd": "coreutils",
    "uname": "coreutils",
    "hostname": "hostname",
    "ps": "procps",
    "free": "procps",
    "uptime": "procps",
    "wordlists": "seclists",
    "node": "nodejs",
    "npm": "npm",
    "pnpm": "pnpm",
    "yarn": "yarnpkg",
    "go": "golang-go",
}

CORE_TOOLS = ("curl", "git", "python3", "ss", "ip", "df", "ps", "whoami")

# --------------------------------------------------------------------------
# Remote-desktop capability components
# --------------------------------------------------------------------------

NOVNC_SOURCE = "https://github.com/novnc/noVNC"
NOVNC_LICENSE = "MPL-2.0"
NOVNC_PACKAGE = "@novnc/novnc"
REMOTE_DESKTOP_CAPABILITY_IDS = (
    "capability:remote-desktop.bridge",
    "capability:remote-desktop.novnc",
    "capability:remote-desktop.tls",
    "capability:remote-desktop.rdp",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def novnc_status() -> dict[str, Any]:
    """Report the bundled noVNC client honestly, from the real build inputs.

    noVNC is a build-time dependency: it is bundled into the single-file React
    document by Vite. There is nothing for the operator to install at runtime,
    so the only truthful states are "bundled" (the dependency is declared and a
    build exists), "declared-not-built", and "absent".
    """
    root = _repo_root()
    declared = ""
    try:
        package = json.loads(read_owner_text(root / "package.json", max_bytes=256 * 1024))
        declared = str((package.get("dependencies") or {}).get(NOVNC_PACKAGE)
                       or (package.get("devDependencies") or {}).get(NOVNC_PACKAGE) or "")
    except (OSError, ValueError):
        declared = ""
    installed_version = ""
    try:
        manifest = json.loads(read_owner_text(
            root / "node_modules" / NOVNC_PACKAGE.replace("/", os.sep) / "package.json", max_bytes=256 * 1024,
        ))
        installed_version = str(manifest.get("version") or "")
    except (OSError, ValueError):
        installed_version = ""
    built = (root / "dist" / "index.html").is_file()
    if declared and built:
        state, installed = "bundled", True
    elif declared:
        state, installed = "declared-not-built", False
    else:
        state, installed = "absent", False
    return {
        "id": "capability:remote-desktop.novnc",
        "kind": "capability",
        "name": "novnc",
        "title": "noVNC RFB client (bundled)",
        "state": state,
        "installed": installed,
        "required": False,
        "version": installed_version or declared or None,
        "declared": declared or None,
        "purpose": "Renders the live remote framebuffer and forwards keyboard/mouse input.",
        "source": NOVNC_SOURCE,
        "license": NOVNC_LICENSE,
        "installation": (
            "Build-time dependency installed by `npm ci` and inlined into the production document by `npm run build`. "
            "No runtime download, no third-party script executed from the network."
        ),
        "message": (
            "The remote-desktop window cannot render until the React document is built with noVNC present "
            "(run `npm ci && npm run build`)."
            if not installed else
            "noVNC is bundled in the current production document."
        ),
    }


def remote_desktop_capability_items() -> list[dict[str, Any]]:
    """Capability rows for the remote-desktop feature (state, license, needs)."""
    try:
        from remote_desktop import RemoteDesktopManager  # type: ignore
    except ImportError:
        from backend.remote_desktop import RemoteDesktopManager  # type: ignore
    listing: list[dict[str, Any]] = []
    for item in RemoteDesktopManager.dependency_items():
        entry = dict(item)
        if not str(entry.get("id", "")).startswith("capability:"):
            entry["id"] = f"capability:{entry['id']}"
        entry.setdefault("family", "authorized-remote-desktop")
        entry.setdefault("role", entry.get("purpose"))
        listing.append(entry)
    return listing
EXTRA_RUNTIME_DEPENDENCIES: tuple[dict[str, Any], ...] = (
    {
        "id": "runtime:nodejs",
        "kind": "runtime",
        "name": "node",
        "title": "Node.js",
        "role": "desktop frontend and build scripts",
        "family": "development",
        "required": False,
        "method": "apt",
    },
    {
        "id": "runtime:npm",
        "kind": "runtime",
        "name": "npm",
        "title": "npm",
        "role": "frontend dependency management and packaging",
        "family": "development",
        "required": False,
        "method": "apt",
    },
    {
        "id": "runtime:pnpm",
        "kind": "runtime",
        "name": "pnpm",
        "title": "pnpm",
        "role": "optional package manager",
        "family": "development",
        "required": False,
        "method": "apt",
    },
    {
        "id": "runtime:yarn",
        "kind": "runtime",
        "name": "yarn",
        "title": "yarn",
        "role": "optional package manager",
        "family": "development",
        "required": False,
        "method": "apt",
    },
    {
        "id": "runtime:go",
        "kind": "runtime",
        "name": "go",
        "title": "Go",
        "role": "optional toolchain for Go-based security tools",
        "family": "development",
        "required": False,
        "method": "apt",
    },
)
OLLAMA_SOURCE = "https://ollama.com/download"
_PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,127}(?::[a-z0-9]{1,32})?$")
_RESERVED_PACKAGES = {
    "all", "container", "containers", "everything", "flatpak", "image", "images",
    "network", "package", "packages", "pkg", "process", "processes", "program",
    "service", "snap", "unit", "volume",
}


def custom_package_proposal(raw_name: str) -> dict[str, Any]:
    """Create a typed apt proposal for an exact operator-entered package name.

    This deliberately accepts only a Debian package identifier—not a command,
    URL, repository, PPA, local .deb, or installer script. Candidate/version
    and dependency impact are observed by the existing apt preflight before the
    separately approved root mutation.
    """
    if not isinstance(raw_name, str):
        raise ValueError("package name must be a string")
    name = raw_name.strip().lower()
    if not _PACKAGE_RE.fullmatch(name) or name in _RESERVED_PACKAGES:
        raise ValueError("enter one exact Debian/Kali package name (for example `ripgrep`)")
    return {
        "id": f"custom:package:{name}",
        "kind": "package",
        "name": name,
        "title": name,
        "state": "operator-requested",
        "installed": False,
        "required": False,
        "method": "apt",
        "apt_package": name,
        "auto_install": False,
        "requires_root": True,
        "source": "configured Debian/Kali apt repositories",
        "license": "distro package metadata (review before approval)",
        "permissions": ["root-required", "apt-network", "no-password-capture"],
        "commands": [
            f"apt-cache policy {name}",
            f"apt-cache show {name}",
            f"apt-get -s --no-remove install {name}",
            f"apt-get --assume-yes --no-remove install {name}",
        ],
        "plan_request": f"install package {name}",
        "message": (
            f"Vortex Terminal will create a reviewed apt plan for `{name}`. It first checks package metadata, "
            "installed/candidate versions, holds, and dependency impact. The mutation requires OS-level "
            "root approval; Vortex Terminal never captures a sudo password. After success, refresh/rescan discovers "
            "new safe-PATH executables so they can appear in Tools and remain Guardian-gated."
        ),
    }


def _probe_name(name: str) -> dict[str, Any]:
    try:
        from vortex_backend import probe_executable
    except ImportError:
        from backend.vortex_backend import probe_executable
    return probe_executable(name, include_version=False)


def _agent_proposal(agent_id: str) -> dict[str, Any]:
    try:
        from agents.install import proposal
    except ImportError:
        from backend.agents.install import proposal
    return proposal(agent_id)


def _extra_runtime_items() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for meta in EXTRA_RUNTIME_DEPENDENCIES:
        probe = _probe_name(str(meta["name"]))
        installed = probe.get("state") in {"installed", "blocked"}
        items.append({
            "id": meta["id"],
            "kind": meta["kind"],
            "name": meta["name"],
            "title": meta["title"],
            "role": meta["role"],
            "family": meta["family"],
            "state": probe.get("state"),
            "installed": installed,
            "required": bool(meta.get("required")),
            "method": meta.get("method") or "operator-manual",
            "apt_package": APT_PACKAGES.get(str(meta["name"])),
            "path": probe.get("path"),
            "version": probe.get("version"),
            "security_flags": probe.get("security_flags") or [],
        })
    return items


def _load_runtime_settings() -> dict[str, Any]:
    try:
        from config import load_settings
    except ImportError:
        from backend.config import load_settings
    return load_settings()


GGUF_MANUAL_SOURCES: tuple[dict[str, str], ...] = (
    {
        "filename": "Llama-3.2-3B-Instruct-Q4_K_M.gguf",
        "role": "fast conversation / explanation",
        "source": "https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF",
    },
    {
        "filename": "Qwen2.5-3B-Instruct-Q4_K_M.gguf",
        "role": "planning / analysis advisory",
        "source": "https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF",
    },
)


def _gguf_items() -> list[dict[str, Any]]:
    """Curated on-device GGUF files and the local inference engine.

    Weights are never shipped in the GitHub checkout or the .deb — they are
    too large. The inventory reports presence honestly and points the operator
    at a reviewed manual download or the Models import picker.
    """
    items: list[dict[str, Any]] = []
    snapshot: dict[str, Any] = {}
    try:
        try:
            from models.gguf import KNOWN_FILES, status as gguf_status
        except ImportError:
            from backend.models.gguf import KNOWN_FILES, status as gguf_status  # type: ignore
        snapshot = gguf_status(_load_runtime_settings()) or {}
        known = tuple(KNOWN_FILES)
    except Exception:
        snapshot = {}
        known = tuple(row["filename"] for row in GGUF_MANUAL_SOURCES)
    present = {str(name) for name in (snapshot.get("curated_present") or []) if name}
    files = {str(item.get("name")): item for item in (snapshot.get("files") or []) if item.get("name")}
    engine = snapshot.get("engine") if isinstance(snapshot.get("engine"), dict) else {}
    engine_ready = str(engine.get("state") or "") in {"ready", "test-double"}
    items.append({
        "id": "runtime:gguf-engine",
        "kind": "runtime",
        "name": "gguf-engine",
        "title": "GGUF inference engine",
        "role": "on-device llama.cpp / llamafile",
        "family": "models",
        "state": engine.get("state") or "unavailable",
        "installed": engine_ready,
        "required": False,
        "method": "operator-manual",
        "apt_package": None,
        "path": engine.get("cli") or engine.get("llamafile"),
        "version": None,
        "detail": engine.get("detail") or snapshot.get("reason"),
        "source": "llama-cpp-python, llama-cli, or managed llamafile",
    })
    for row in GGUF_MANUAL_SOURCES:
        name = row["filename"]
        if name not in known and name not in present:
            continue
        found = files.get(name) or {}
        installed = bool(found.get("valid")) or name in present
        items.append({
            "id": f"data:gguf:{name}",
            "kind": "dataset",
            "name": name,
            "title": name,
            "role": row["role"],
            "family": "models",
            "state": "installed" if installed else "absent",
            "installed": installed,
            "required": False,
            "method": "operator-manual",
            "apt_package": None,
            "path": found.get("path"),
            "version": found.get("quant"),
            "detail": found.get("reason") or ("Place this file in models/ then tap Refresh." if not installed else "Valid GGUF on this host."),
            "source": row["source"],
            "license": "upstream model license (review before download)",
        })
    return items


def _gguf_proposal(item: dict[str, Any]) -> dict[str, Any]:
    source = str(item.get("source") or "")
    name = str(item.get("name") or "")
    if item.get("id") == "runtime:gguf-engine":
        commands = [
            "# Pick one local engine. Vortex Terminal will not pip-install or download for you.",
            "pip install --user llama-cpp-python",
            "# or install a llama-cli / llama.cpp binary on a safe PATH",
            "# or open Models → llamafile and confirm the managed download",
        ]
        message = (
            "On-device GGUF inference needs llama-cpp-python, llama-cli, or llamafile. "
            "The app stays usable without them (council + deterministic core)."
        )
    else:
        commands = [
            f"# Review the model card and license: {source}",
            f"# Download {name} yourself (browser or huggingface-cli). Vortex Terminal never silent-downloads weights.",
            f"# Place the file in ~/linux-vortex-terminal/models/ or $VORTEX_MODELS_DIR, then tap Refresh.",
            "# Or open Models and import a local .gguf file already on this disk.",
        ]
        message = (
            f"{name} is not in the GitHub tree or the apt package (weights are too large). "
            "Download it manually, drop it in models/, then Refresh. Nothing is executed until you do."
        )
    return {
        **item,
        "auto_install": False,
        "license": item.get("license") or "Review upstream license terms",
        "permissions": ["operator-manual", "local-storage", "no-silent-download"],
        "commands": commands,
        "message": message,
    }


def _ollama_items() -> list[dict[str, Any]]:
    try:
        from models.router import MODEL_CATALOG, model_status
    except ImportError:
        from backend.models.router import MODEL_CATALOG, model_status

    ollama_probe = _probe_name("ollama")
    binary_installed = ollama_probe.get("state") == "installed"
    model = model_status(_load_runtime_settings()) or {}
    local = model.get("local") or {}
    endpoint = local.get("endpoint") or "http://127.0.0.1:11434"
    api_state = local.get("state") or ("installed" if binary_installed else "absent")
    installed_candidates = set(local.get("installed_candidates") or [])
    catalog = [
        {
            "name": name,
            "optional": bool(meta.get("optional")),
            "label": meta.get("label") or name,
            "roles": list(meta.get("roles") or []),
            "installed": name in installed_candidates,
        }
        for name, meta in MODEL_CATALOG.items()
    ]
    missing_required = [item["name"] for item in catalog if not item["optional"] and not item["installed"]]
    missing_optional = [item["name"] for item in catalog if item["optional"] and not item["installed"]]
    present = sorted(installed_candidates)

    runtime_state = "healthy" if api_state == "healthy" else ("installed" if binary_installed else api_state)
    runtime_detail = local.get("message") or local.get("reason") or "Loopback runtime unavailable."
    if binary_installed and api_state != "healthy":
        runtime_detail = "Ollama CLI is installed, but the loopback API is not healthy yet."

    models_installed = api_state == "healthy" and not missing_required
    model_pool_state = "installed" if models_installed else ("partial" if present else ("unavailable" if binary_installed else "absent"))
    model_detail = (
        f"Installed: {', '.join(present) if present else 'none'} · "
        f"Missing core: {', '.join(missing_required) if missing_required else 'none'} · "
        f"Missing optional: {', '.join(missing_optional) if missing_optional else 'none'}"
    )

    return [
        {
            "id": "runtime:ollama",
            "kind": "runtime",
            "name": "ollama",
            "title": "Ollama (loopback)",
            "role": "local model runtime",
            "family": "models",
            "state": runtime_state,
            "installed": api_state == "healthy",
            "required": False,
            "method": "operator-manual",
            "apt_package": None,
            "path": ollama_probe.get("path"),
            "version": ollama_probe.get("version"),
            "endpoint": endpoint,
            "api_state": api_state,
            "binary_state": ollama_probe.get("state"),
            "binary_installed": binary_installed,
            "installed_candidates": present,
            "missing_candidates": missing_required + missing_optional,
            "missing_required_candidates": missing_required,
            "missing_optional_candidates": missing_optional,
            "source": f"{OLLAMA_SOURCE} (operator-installed; loopback only)",
            "detail": runtime_detail,
        },
        {
            "id": "data:ollama-models",
            "kind": "dataset",
            "name": "ollama-model-pool",
            "title": "Local AI model pool",
            "role": "Phi-4-mini, Qwen3, Llama 3.2, optional Gemma",
            "family": "models",
            "state": model_pool_state,
            "installed": models_installed,
            "required": False,
            "method": "operator-manual",
            "apt_package": None,
            "path": endpoint,
            "version": None,
            "endpoint": endpoint,
            "runtime_present": binary_installed,
            "runtime_api_state": api_state,
            "installed_candidates": present,
            "missing_candidates": missing_required + missing_optional,
            "missing_required_candidates": missing_required,
            "missing_optional_candidates": missing_optional,
            "detail": model_detail,
            "source": f"{OLLAMA_SOURCE} (models pulled locally through Ollama)",
        },
    ]


def inventory() -> dict[str, Any]:
    try:
        from adapter_registry import TOOL_CATALOG
        from agents.council import discover
        from sandbox import isolation_status
    except ImportError:
        from backend.adapter_registry import TOOL_CATALOG
        from backend.agents.council import discover
        from backend.sandbox import isolation_status

    items: list[dict[str, Any]] = []
    for name, meta in TOOL_CATALOG.items():
        probe = _probe_name(name)
        installed = probe.get("state") == "installed"
        apt = APT_PACKAGES.get(name)
        items.append({
            "id": f"tool:{name}",
            "kind": "tool",
            "name": name,
            "title": name,
            "role": meta.get("role"),
            "family": meta.get("family"),
            "state": probe.get("state"),
            "installed": installed,
            "required": name in CORE_TOOLS,
            "method": "apt" if apt else "operator-manual",
            "apt_package": apt,
            "path": probe.get("path"),
            "version": probe.get("version"),
            "security_flags": probe.get("security_flags") or [],
        })

    items.extend(_extra_runtime_items())

    for agent in discover():
        if not isinstance(agent, dict) or not agent.get("id"):
            continue
        healthy = bool((agent.get("health") or {}).get("healthy"))
        items.append({
            "id": f"agent:{agent['id']}",
            "kind": "agent",
            "name": agent["id"],
            "title": agent.get("name") or agent["id"],
            "role": "advisory-only",
            "family": "agent-council",
            "state": agent.get("status") or "missing",
            "installed": healthy,
            "required": False,
            "method": "operator-manual",
            "apt_package": None,
            "path": (agent.get("health") or {}).get("path"),
            "version": agent.get("version"),
            "source": agent.get("source"),
            "license": (agent.get("configuration") or {}).get("license"),
        })

    isolation = isolation_status()
    docker = isolation.get("container_runtime") or isolation
    items.append({
        "id": "runtime:docker",
        "kind": "runtime",
        "name": "docker-or-podman",
        "title": "Docker or Podman",
        "role": "optional isolation probe",
        "family": "containers",
        "state": docker.get("state"),
        "installed": bool(docker.get("available")),
        "required": False,
        "method": "apt",
        "apt_package": "docker.io",
        "path": docker.get("path"),
        "version": docker.get("version"),
    })

    try:
        from security.scanners import discover_wordlist
    except ImportError:
        from backend.security.scanners import discover_wordlist
    wordlist = discover_wordlist("")
    wordlist_needed = any(_probe_name(name).get("state") == "installed" for name in ("ffuf", "gobuster"))
    if wordlist_needed or wordlist.get("state") != "observed":
        items.append({
            "id": "data:wordlists",
            "kind": "dataset",
            "name": "wordlists",
            "title": "Reviewed wordlists",
            "role": "ffuf/gobuster content discovery",
            "family": "authorized-content-discovery",
            "state": "installed" if wordlist.get("state") == "observed" else "absent",
            "installed": wordlist.get("state") == "observed",
            "required": False,
            "method": "apt",
            "apt_package": "seclists",
            "path": wordlist.get("path"),
            "version": None,
            "detail": wordlist.get("message") or wordlist.get("path"),
        })

    items.extend(_ollama_items())
    items.extend(_gguf_items())

    # Remote-desktop capability rows are reported with their own state: they are
    # in-tree/bundled components with license and installation requirements, not
    # host tools, so they never appear as "install this with apt" suggestions.
    capabilities: list[dict[str, Any]] = []
    try:
        capabilities = remote_desktop_capability_items()
    except Exception as exc:  # never let capability reporting break the inventory
        capabilities = [{
            "id": "capability:remote-desktop.bridge",
            "kind": "capability",
            "name": "websocket-rfb-bridge",
            "title": "Remote-desktop bridge",
            "state": "unavailable",
            "installed": False,
            "required": False,
            "version": None,
            "purpose": "Authorized remote-desktop sessions.",
            "source": "Vortex Terminal (in-tree, MIT)",
            "license": "MIT",
            "installation": "Investigate the sidecar error before using remote desktop.",
            "detail": f"capability probe failed: {type(exc).__name__}",
        }]

    missing = [item for item in items if not item["installed"]]
    present = [item for item in items if item["installed"]]
    return {
        "product": "Vortex Terminal",
        "auto_install": False,
        "sudo": False,
        "note": "Vortex Terminal never silently installs software and never captures a sudo password.",
        "counts": {
            "total": len(items),
            "installed": len(present),
            "missing": len(missing),
            "required_missing": sum(1 for item in missing if item["required"]),
        },
        "items": items,
        "present": present,
        "missing": missing,
        "capabilities": capabilities,
        "remote_desktop": {
            "protocols": [
                {"id": "vnc", "status": "supported"},
                {"id": "rdp", "status": "not_implemented"},
            ],
            "components": capabilities,
        },
    }


def _ollama_runtime_proposal(item: dict[str, Any]) -> dict[str, Any]:
    endpoint = str(item.get("endpoint") or "http://127.0.0.1:11434")
    missing = list(item.get("missing_required_candidates") or []) + list(item.get("missing_optional_candidates") or [])
    commands = []
    if item.get("binary_installed"):
        commands.extend([
            "# The Ollama binary is already present on this host.",
            "# Start or restart the loopback runtime, then verify the local API:",
            "ollama serve",
            f"curl {endpoint}/api/version",
        ])
        message = "Ollama is installed, but the loopback API is not healthy. Start the runtime and then verify the API before using local AI."
    else:
        commands.extend([
            "# Preferred: install from the Models view (operator-confirmed, digest-verified user-space runtime).",
            f"# Manual alternative - review the official installer and license: {OLLAMA_SOURCE}",
            "# Vortex Terminal will not run an unreviewed internet installer for you.",
            "# After installation, start the loopback runtime and verify it:",
            "ollama serve",
            f"curl {endpoint}/api/version",
        ])
        message = "Ollama is not installed on this host. Install it from the Models view (verified, operator-confirmed) or manually, keep it bound to loopback, and then verify the local API."
    if missing:
        commands.extend([
            "# Then pull the recommended local models:",
            *[f"ollama pull {name}" for name in missing],
            f"curl {endpoint}/api/tags",
        ])
    return {
        **item,
        "auto_install": False,
        "license": "Review upstream license terms",
        "permissions": ["loopback-only", "operator-manual", "no-sudo-from-vortex"],
        "commands": commands,
        "message": message,
    }


def _ollama_model_pool_proposal(item: dict[str, Any]) -> dict[str, Any]:
    endpoint = str(item.get("endpoint") or "http://127.0.0.1:11434")
    missing_required = list(item.get("missing_required_candidates") or [])
    missing_optional = list(item.get("missing_optional_candidates") or [])
    installed = list(item.get("installed_candidates") or [])
    commands = []
    if not item.get("runtime_present"):
        commands.extend([
            "# Install Ollama first; the model pool cannot be pulled until the local runtime exists.",
            f"# Official download page: {OLLAMA_SOURCE}",
        ])
    if item.get("runtime_api_state") != "healthy":
        commands.extend([
            "# Start the local loopback API before pulling or verifying models:",
            "ollama serve",
            f"curl {endpoint}/api/version",
        ])
    if missing_required or missing_optional:
        commands.append("# Pull the missing models locally:")
        commands.extend([f"ollama pull {name}" for name in missing_required + missing_optional])
    commands.extend([
        "# Verify the installed model set:",
        f"curl {endpoint}/api/tags",
        "# Optional: inspect loaded models at runtime:",
        "ollama ps",
    ])
    if missing_required:
        message = (
            "The core local model pool is incomplete. Pull the missing recommended models from the Models view (or `ollama pull` locally) before relying on local-AI-first routing."
        )
    elif missing_optional:
        message = (
            "The core local model pool is present. The optional specialist model is still missing and can be added later if needed."
        )
    elif installed:
        message = "The recommended local model pool is already installed. No additional download is required."
    else:
        message = "No verified local models are available yet. Pull the recommended models after the Ollama runtime is ready."
    return {
        **item,
        "auto_install": False,
        "license": "Per-model upstream license",
        "permissions": ["operator-manual", "local-storage", "loopback-only"],
        "commands": commands,
        "message": message,
    }


def _deps_hint(item_id: str, proposal: dict[str, Any], settings: dict[str, Any] | None) -> dict[str, Any]:
    """Best-effort AI explanation of a dependency proposal. Never raises."""
    try:
        try:
            from models.assist import assist as _assist
        except ImportError:
            from backend.models.assist import assist as _assist  # type: ignore
        return _assist(
            "deps",
            f"Explain dependency proposal for {item_id}: {proposal.get('message')}",
            context={"id": item_id, "requires_root": proposal.get("requires_root", False)},
            settings=settings or {},
        )
    except Exception:
        return {"function": "deps", "available": False, "hint": ""}


def proposal_for(item_id: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    data = inventory()
    item = next((row for row in data["items"] if row["id"] == item_id or row["name"] == item_id), None)
    if not item:
        return {"id": item_id, "state": "unknown", "auto_install": False, "message": "Unknown dependency."}
    if str(item.get("id") or "").startswith("data:gguf:") or item.get("id") == "runtime:gguf-engine":
        proposal = _gguf_proposal(item)
        proposal["ai_hint"] = _deps_hint(item_id, proposal, settings)
        return proposal
    if item["id"] == "runtime:ollama":
        proposal = _ollama_runtime_proposal(item)
        proposal["ai_hint"] = _deps_hint(item_id, proposal, settings)
        return proposal
    if item["id"] == "data:ollama-models":
        proposal = _ollama_model_pool_proposal(item)
        proposal["ai_hint"] = _deps_hint(item_id, proposal, settings)
        return proposal
    if item["installed"]:
        if item.get("state") == "blocked":
            flags = ", ".join(item.get("security_flags") or ["path-safety warning"])
            proposal = {
                **item,
                "auto_install": False,
                "message": f"Already present on this host at {item.get('path') or 'an existing path'}, but Vortex Terminal flagged it for review ({flags}). Reinstall is not required.",
            }
            proposal["ai_hint"] = _deps_hint(item_id, proposal, settings)
            return proposal
        proposal = {**item, "auto_install": False, "message": "Already present on this host. No install is required."}
        proposal["ai_hint"] = _deps_hint(item_id, proposal, settings)
        return proposal
    if item["kind"] == "agent":
        extra = _agent_proposal(item["name"])
        proposal = {
            **item,
            **extra,
            "id": item["id"],
            "auto_install": False,
            "message": extra.get("message") or "Install this agent yourself after reviewing source and license.",
        }
        proposal["ai_hint"] = _deps_hint(item_id, proposal, settings)
        return proposal
    if item.get("method") == "apt" and item.get("apt_package"):
        pkg = item["apt_package"]
        install_message = (
            f"{item['title']} can be installed with the reviewed apt adapter. "
            "Vortex Terminal will build a typed plan. Root is required; no sudo password is captured. "
            "Approve the plan only on a host you administer."
        )
        if item.get("kind") == "dataset":
            install_message = (
                f"{item['title']} are used only as operator-provided scan inputs. "
                "Vortex Terminal will build a reviewed apt plan for the distro wordlist package and will not substitute /etc/passwd or another sensitive file."
            )
        proposal = {
            **item,
            "auto_install": False,
            "requires_root": True,
            "source": "Debian/Kali apt",
            "license": "distro package",
            "permissions": ["root-required", "apt-network", "no-password-capture"],
            "commands": [
                "sudo apt-get update",
                f"sudo apt-get install --assume-yes --no-remove {pkg}",
            ],
            "plan_request": f"install package {pkg}",
            "message": install_message,
        }
        proposal["ai_hint"] = _deps_hint(item_id, proposal, settings)
        return proposal
    proposal = {
        **item,
        "auto_install": False,
        "commands": [
            f"# Review upstream documentation for {item['title']}.",
            "# Vortex Terminal will not download or execute an unreviewed installer.",
        ],
        "message": "No reviewed apt package is mapped. Install remains operator-controlled.",
    }
    proposal["ai_hint"] = _deps_hint(item_id, proposal, settings)
    return proposal
