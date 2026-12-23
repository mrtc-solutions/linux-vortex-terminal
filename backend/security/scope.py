"""Engagement scope checks independent of the planner."""
from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlparse


def _unwrap_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = (value or "").strip().strip("[]").lower()
    if not text:
        return None
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _parse_network(value: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    text = (value or "").strip().lower()
    if "/" not in text or "://" in text:
        return None
    try:
        return ipaddress.ip_network(text, strict=False)
    except ValueError:
        return None


def _host(value: str) -> str:
    text = (value or "").strip().lower()
    if "://" in text:
        parsed = urlparse(text)
        host = (parsed.hostname or text).lower().rstrip(".")
        ip = _unwrap_ip(host)
        return str(ip) if ip is not None else host
    if text.startswith("[") and "]" in text:
        inner = text[1:text.index("]")]
        ip = _unwrap_ip(inner)
        return str(ip) if ip is not None else inner
    # Bare IPv6 address (contains multiple colons)
    if text.count(":") >= 2 and "/" not in text:
        ip = _unwrap_ip(text)
        if ip is not None:
            return str(ip)
    stripped = text.split("/", 1)[0].split(":", 1)[0].rstrip(".")
    ip = _unwrap_ip(stripped)
    return str(ip) if ip is not None else stripped


def excluded(target: str, engagement: dict[str, Any] | None) -> bool:
    if not engagement:
        return False
    value = (target or "").strip().lower().rstrip(".")
    host = _host(target)
    target_ip = _unwrap_ip(host)
    target_net = _parse_network(value)
    for item in engagement.get("excluded_targets") or []:
        raw = str(item).strip().lower().rstrip(".")
        if not raw:
            continue
        wildcard = raw.startswith("*.")
        if wildcard:
            raw = raw[2:].lstrip(".")
            if not raw:
                continue
        item_net = _parse_network(raw)
        if item_net is not None:
            if target_ip is not None and target_ip.version == item_net.version and target_ip in item_net:
                return True
            if target_net is not None and target_net.version == item_net.version and target_net.overlaps(item_net):
                return True
            continue
        item_host = _host(raw)
        item_ip = _unwrap_ip(item_host)
        if target_ip is not None and item_ip is not None and target_ip == item_ip:
            return True
        if target_net is not None and item_ip is not None and item_ip.version == target_net.version and item_ip in target_net:
            return True
        if wildcard:
            if item_host and not item_ip and host.endswith("." + item_host):
                return True
            continue
        if value == raw or host == item_host or (item_host and not item_ip and host.endswith("." + item_host)):
            return True
    return False


def environment_class(engagement: dict[str, Any] | None, lab_mode: bool = False) -> str:
    if engagement and engagement.get("environment"):
        return str(engagement["environment"])
    if lab_mode:
        return "authorized-lab"
    if engagement:
        return "authorized-assessment"
    return "local-admin"
