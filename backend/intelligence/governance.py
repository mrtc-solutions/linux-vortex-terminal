"""Model eligibility derived from the existing local model governance system.

No downloads, no upgrades, no paid inference, no new external dependency.
Only models already installed locally and activated/approved for analysis or
verification through the existing manager/router governance may participate.
"""
from __future__ import annotations

from typing import Any

_APPROVAL_ROLES = {"analysis", "verification", "reporting", "coding", "planning", "conversation"}
_INTEL_ROLES = {"analysis", "verification"}


def _import_router():
    try:
        from ..models import router
    except ImportError:
        from models import router  # type: ignore
    return router


def _import_manager():
    try:
        from ..models import manager
    except ImportError:
        from models import manager  # type: ignore
    return manager


def approved_models(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return installed, approved eligible models and honest exclusion reasons."""
    settings = settings or {}
    router = _import_router()
    manager = _import_manager()
    status = router.model_status(settings)
    resources = (status.get("local") or {}).get("resources") or router.hardware_profile()
    catalogue = manager.catalog(status=status, settings=settings)
    preferences = catalogue.get("routing_preferences") or {}
    allowlist = settings.get("intelligence_approved_models")
    allowed: set[str] = set()
    if isinstance(allowlist, str) and allowlist.strip():
        allowed = {part.strip() for part in allowlist.split(",") if part.strip()}
    elif isinstance(allowlist, list):
        allowed = {str(item).strip() for item in allowlist if isinstance(item, str) and item.strip()}

    eligible: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def consider(name: str, provider: str, *, roles: list[str], active_roles: list[str],
                 approved_for_analysis: bool, size_gb: float | None, tier: str = "standard") -> None:
        key = (provider, name)
        if key in seen or not name:
            return
        seen.add(key)
        role_approval = bool(set(active_roles) & _APPROVAL_ROLES)
        catalog_approval = bool(set(roles) & _INTEL_ROLES)
        approved = approved_for_analysis or role_approval or catalog_approval
        if allowed:
            approved = approved and name in allowed
        entry = {
            "model": name,
            "provider": provider,
            "roles": sorted(roles),
            "active_roles": sorted(active_roles),
            "approved": approved,
            "approval_basis": (
                "operator allow-list" if allowed and name in allowed
                else "active governance role" if role_approval
                else "curated analysis/verification catalog role" if catalog_approval
                else "not approved for analysis"
            ),
            "approx_size_gb": size_gb,
            "resource_tier": tier,
        }
        if approved:
            eligible.append(entry)
        else:
            excluded.append({**entry, "reason": "Installed but not approved for analytical/verification roles."})

    # 1. Ollama installed & verified via the loopback /api/tags.
    local = status.get("local") or {}
    if local.get("state") == "healthy":
        installed = {str(item.get("name")): item for item in (local.get("models") or []) if isinstance(item, dict)}
        for item in catalogue.get("items") or []:
            name = str(item.get("installed_name") or "")
            if name not in installed:
                continue
            roles = list(item.get("roles") or [])
            size = item.get("approx_size_gb")
            if size is None:
                raw_size = installed[name].get("size")
                size = round(raw_size / (1024 ** 3), 2) if isinstance(raw_size, int) else None
            tier = "low" if (size is not None and size < 2.6) else "standard"
            consider(name, "ollama", roles=roles, active_roles=list(item.get("active_roles") or []),
                     approved_for_analysis=True, size_gb=size, tier=tier)
        for extra in catalogue.get("extras") or []:
            name = str(extra.get("name") or "")
            if name in installed:
                consider(name, "ollama", roles=[], active_roles=list(extra.get("active_roles") or []),
                         approved_for_analysis=False, size_gb=None, tier="standard")

    # 2. On-device GGUF files verified by the existing scan.
    gguf = status.get("gguf") or {}
    if gguf.get("state") == "healthy":
        for item in gguf.get("files") or []:
            if not isinstance(item, dict) or not item.get("valid"):
                continue
            consider(str(item.get("name") or ""), "gguf", roles=["analysis", "verification"],
                     active_roles=[], approved_for_analysis=True,
                     size_gb=round(item["size_bytes"] / (1024 ** 3), 2) if isinstance(item.get("size_bytes"), int) else None,
                     tier="low")

    # 3. Loopback llamafile server, if healthy.
    llamafile = status.get("llamafile") or {}
    if llamafile.get("state") == "healthy":
        for item in llamafile.get("models") or []:
            name = str(item if isinstance(item, str) else (item.get("name") or ""))
            consider(name, "llamafile", roles=["analysis", "verification"], active_roles=[],
                     approved_for_analysis=True, size_gb=None, tier="standard")

    # Never choose the same underlying model twice across providers merely to
    # manufacture faux independence; keep distinct model identities first.
    eligible.sort(key=lambda entry: (
        0 if entry["provider"] == "ollama" else 1,
        0 if "verification" in entry["roles"] else 1,
        entry["approx_size_gb"] if entry["approx_size_gb"] is not None else 99,
        entry["model"],
    ))
    return {
        "eligible": eligible,
        "excluded": excluded,
        "resources": resources,
        "resource_mode": str(resources.get("mode") or "unknown"),
        "ollama_endpoint": local.get("endpoint"),
        "preferences": preferences,
        "policy": {
            "downloads": False,
            "paid_inference": False,
            "automatic_upgrades": False,
            "sequential_by_default": True,
        },
    }


def can_run_sequential_model_evaluation(governance_snapshot: dict[str, Any]) -> bool:
    """True when memory/resources permit at least one local model at a time."""
    resources = governance_snapshot.get("resources") or {}
    mem_available = resources.get("mem_available_mb")
    if isinstance(mem_available, (int, float)) and mem_available < 768:
        return False
    return len(governance_snapshot.get("eligible") or []) > 0
