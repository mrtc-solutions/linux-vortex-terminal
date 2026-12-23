"""Scoped outbound network policy engine and ephemeral allowlist HTTP/CONNECT proxy.

Phase 4 (HIGH-3): enforces engagement target scope, CIDR/host exclusions,
cloud-metadata blocking, private/loopback IP protection, and DNS-rebinding
resistance by pinning every outbound TCP socket directly to its validated
resolved IP address.

When paired with ``unshare --user --map-root-user --net`` and
``netns_relay.py`` (Profile C), the Linux kernel blocks ALL direct outbound
traffic and host loopback access; the ephemeral ``0600`` Unix domain socket
connected to ``ScopedEgressProxy`` is the sole egress path.
"""
from __future__ import annotations

import ipaddress
import os
import re
import select
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    from . import scope as scope_mod
except ImportError:
    try:
        from security import scope as scope_mod  # type: ignore
    except ImportError:
        from backend.security import scope as scope_mod  # type: ignore

# Adapters whose outbound traffic respects HTTP_PROXY / HTTPS_PROXY and can
# execute through ScopedEgressProxy (Profile C when netns_proxy is available,
# or honestly labeled RESTRICTED_HOST_EXECUTION with proxy audit otherwise).
PROXY_ENFORCED_ADAPTERS = frozenset({
    "security.http.headers",
    "security.wpscan.audit",
    "security.whatweb.fingerprint",
    "security.wafw00f.detect",
    "security.httpx.probe",
})

# Always blocked regardless of engagement targets (cloud metadata, link-local
# metadata aliases, unspecified, multicast, reserved).
_ALWAYS_BLOCKED_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),  # Alibaba Cloud metadata
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IPv6 IMDS
    ipaddress.ip_network("ff00::/8"),
)

_PRIVATE_OR_LOOPBACK_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DEFAULT_MAX_CONNECTIONS = 16
_DEFAULT_MAX_HEADER_BYTES = 32 * 1024
_DEFAULT_MAX_TUNNEL_BYTES = 8 * 1024 * 1024
_DEFAULT_CONNECT_TIMEOUT = 5.0
_DEFAULT_IO_TIMEOUT = 15.0
_SAFE_WEB_PORTS = frozenset({80, 443, 8000, 8080, 8443})


def unwrap_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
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


def is_always_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in _ALWAYS_BLOCKED_NETS)


def is_private_or_loopback_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in _PRIVATE_OR_LOOPBACK_NETS)


def ip_explicitly_authorized(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    engagement: dict[str, Any] | None,
) -> bool:
    """True only when engagement scope explicitly authorizes this literal IP/CIDR/localhost."""
    if not engagement:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    for raw in engagement.get("targets") or []:
        entry = str(raw).strip().lower()
        if not entry:
            continue
        if "://" in entry:
            parsed = urlsplit(entry)
            host = (parsed.hostname or "").strip().lower().rstrip(".")
            if host == "localhost" and ip.is_loopback:
                return True
            entry_ip = unwrap_ip(host)
            if entry_ip is not None and entry_ip == ip:
                return True
            continue
        if entry.rstrip(".") == "localhost" and ip.is_loopback:
            return True
        if "/" in entry:
            try:
                net = ipaddress.ip_network(entry, strict=False)
                if ip.version == net.version and ip in net:
                    return True
            except ValueError:
                pass
            continue
        entry_ip = unwrap_ip(entry)
        if entry_ip is not None and entry_ip == ip:
            return True
    return False


def _target_host_and_port_allowed(
    host: str,
    port: int,
    scheme: str,
    engagement: dict[str, Any] | None,
) -> bool:
    if not engagement:
        return False
    host_l = host.strip().strip("[]").lower().rstrip(".")
    host_ip = unwrap_ip(host_l)
    if host_ip is not None:
        host_l = str(host_ip)

    for raw in engagement.get("targets") or []:
        entry = str(raw).strip()
        if not entry:
            continue
        if entry.lower().startswith(("http://", "https://")):
            parsed = urlsplit(entry)
            e_scheme = parsed.scheme.lower()
            e_host_raw = (parsed.hostname or "").strip().lower().rstrip(".")
            e_ip = unwrap_ip(e_host_raw)
            e_host = str(e_ip) if e_ip is not None else e_host_raw
            try:
                e_port = parsed.port or (443 if e_scheme == "https" else 80)
            except ValueError:
                continue
            if scheme == "connect":
                # For HTTPS CONNECT, scheme isn't sent explicitly; match host + pinned port.
                if host_l == e_host and port == e_port:
                    return True
            elif scheme == e_scheme and host_l == e_host and port == e_port:
                return True
            continue

        entry_l = entry.lower().rstrip(".")
        if "/" in entry_l:
            if host_ip is None:
                continue
            try:
                net = ipaddress.ip_network(entry_l, strict=False)
            except ValueError:
                continue
            if host_ip.version == net.version and host_ip in net and port in _SAFE_WEB_PORTS:
                return True
            continue

        e_ip = unwrap_ip(entry_l)
        if e_ip is not None:
            if host_ip is not None and host_ip == e_ip and port in _SAFE_WEB_PORTS:
                return True
            continue

        # Bare hostname authorizes exact host and true DNS subdomains on safe web ports.
        if (host_l == entry_l or host_l.endswith("." + entry_l)) and port in _SAFE_WEB_PORTS:
            return True

    return False


def resolve_and_validate_endpoint(
    host: str,
    port: int,
    *,
    scheme: str,
    engagement: dict[str, Any] | None,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> tuple[bool, list[str], str]:
    """Validate destination host, port, exclusions, DNS resolution, and SSRF policy.

    Returns ``(allowed, validated_ip_strings, reason)``. Every single resolved
    IP must pass policy checks so round-robin DNS cannot bypass exclusions or
    metadata/private-IP restrictions.
    """
    if not host or not isinstance(host, str) or _CONTROL_RE.search(host) or len(host) > 255:
        return False, [], "invalid_host"
    if not isinstance(port, int) or port < 1 or port > 65535:
        return False, [], "invalid_port"
    if not engagement or engagement.get("status") != "active":
        return False, [], "no_active_engagement"
    if scheme not in {"http", "https", "connect"}:
        return False, [], "unsupported_scheme"

    clean_host = host.strip().strip("[]").lower().rstrip(".")
    if scope_mod.excluded(clean_host, engagement):
        return False, [], "excluded_host"
    if not _target_host_and_port_allowed(clean_host, port, scheme, engagement):
        return False, [], "out_of_scope_target_or_port"

    literal_ip = unwrap_ip(clean_host)
    raw_ips: list[str]
    if literal_ip is not None:
        raw_ips = [str(literal_ip)]
    else:
        try:
            infos = resolver(clean_host, port, type=socket.SOCK_STREAM)
        except OSError:
            return False, [], "dns_resolution_failed"
        seen: set[str] = set()
        raw_ips = []
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            ip_str = str(sockaddr[0])
            ip_obj = unwrap_ip(ip_str)
            if ip_obj is None:
                continue
            norm = str(ip_obj)
            if norm not in seen:
                seen.add(norm)
                raw_ips.append(norm)
        if not raw_ips:
            return False, [], "dns_empty_result"

    validated: list[str] = []
    for ip_str in raw_ips:
        ip_obj = unwrap_ip(ip_str)
        if ip_obj is None:
            return False, [], "invalid_resolved_ip"
        if is_always_blocked_ip(ip_obj):
            return False, [], "metadata_or_reserved_ip_blocked"
        if is_private_or_loopback_ip(ip_obj) and not ip_explicitly_authorized(ip_obj, engagement):
            return False, [], "private_or_loopback_ip_not_authorized"
        if scope_mod.excluded(str(ip_obj), engagement):
            return False, [], "excluded_resolved_ip"
        validated.append(str(ip_obj))

    return True, validated, "allowed"


def supports_proxy_enforcement(adapter_id: str) -> bool:
    return str(adapter_id or "") in PROXY_ENFORCED_ADAPTERS


def build_proxy_env(proxy_url: str) -> dict[str, str]:
    """Environment variables forcing HTTP/HTTPS tools through ScopedEgressProxy."""
    return {
        "HTTP_PROXY": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "http_proxy": proxy_url,
        "https_proxy": proxy_url,
        "NO_PROXY": "",
        "no_proxy": "",
    }


def _read_http_head(conn: socket.socket, max_bytes: int = _DEFAULT_MAX_HEADER_BYTES) -> tuple[bytes, bytes] | None:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None
    idx = buf.index(b"\r\n\r\n") + 4
    return bytes(buf[:idx]), bytes(buf[idx:])


def _send_error(conn: socket.socket, code: int, label: str, reason: str) -> None:
    body = f"Vortex egress policy blocked: {reason}\n".encode("ascii", errors="replace")
    msg = (
        f"HTTP/1.1 {code} {label}\r\n"
        "Content-Type: text/plain; charset=ascii\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii") + body
    try:
        conn.sendall(msg)
    except OSError:
        pass


def _relay_bidirectional(
    a: socket.socket,
    b: socket.socket,
    *,
    io_timeout: float,
    max_bytes: int,
) -> int:
    total = 0
    sockets = [a, b]
    while sockets:
        readable, _, errored = select.select(sockets, [], sockets, io_timeout)
        if errored or not readable:
            break
        for src in readable:
            dst = b if src is a else a
            try:
                data = src.recv(16384)
            except OSError:
                return total
            if not data:
                return total
            total += len(data)
            if total > max_bytes:
                return total
            try:
                dst.sendall(data)
            except OSError:
                return total
    return total


class ScopedEgressProxy:
    """Ephemeral allowlisting HTTP/CONNECT proxy with IP pinning and audit logging."""

    def __init__(
        self,
        engagement: dict[str, Any],
        *,
        use_unix_socket: bool = False,
        resolver: Callable[..., list[Any]] = socket.getaddrinfo,
        connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        io_timeout: float = _DEFAULT_IO_TIMEOUT,
        max_connections: int = _DEFAULT_MAX_CONNECTIONS,
        max_tunnel_bytes: int = _DEFAULT_MAX_TUNNEL_BYTES,
    ) -> None:
        self.engagement = dict(engagement)
        self.use_unix_socket = bool(use_unix_socket)
        self.resolver = resolver
        self.connect_timeout = float(connect_timeout)
        self.io_timeout = float(io_timeout)
        self.max_tunnel_bytes = int(max_tunnel_bytes)
        self._sem = threading.BoundedSemaphore(max(1, int(max_connections)))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.decisions: list[dict[str, Any]] = []
        self._tmpdir: str | None = None
        self.socket_path: str | None = None
        self.host: str | None = None
        self.port: int | None = None
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    @property
    def proxy_url(self) -> str:
        if self.use_unix_socket:
            return f"unix://{self.socket_path}"
        return f"http://{self.host}:{self.port}"

    def start(self) -> "ScopedEgressProxy":
        if self.use_unix_socket:
            self._tmpdir = tempfile.mkdtemp(prefix="vtx-egress-")
            os.chmod(self._tmpdir, 0o700)
            self.socket_path = str(Path(self._tmpdir) / "proxy.sock")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(self.socket_path)
            os.chmod(self.socket_path, 0o600)
            sock.listen(16)
        else:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            self.host, self.port = sock.getsockname()
            sock.listen(16)
        sock.settimeout(0.25)
        self._sock = sock
        self._thread = threading.Thread(target=self._serve, name="vtx-egress-proxy", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None

    def __enter__(self) -> "ScopedEgressProxy":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    def _record(self, action: str, method: str, host: str, port: int, ip: str | None, reason: str) -> None:
        with self._lock:
            if len(self.decisions) < 200:
                self.decisions.append({
                    "action": action,
                    "method": method[:16],
                    "host": host[:128],
                    "port": port,
                    "resolved_ip": ip,
                    "reason": reason,
                    "ts": round(time.time(), 3),
                })

    def _serve(self) -> None:
        while not self._stop.is_set() and self._sock is not None:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._sem.acquire(blocking=False):
                _send_error(conn, 429, "Too Many Requests", "proxy connection cap reached")
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()

    def _connect_pinned(self, ip_str: str, port: int) -> socket.socket:
        ip_obj = ipaddress.ip_address(ip_str)
        family = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
        upstream = socket.socket(family, socket.SOCK_STREAM)
        upstream.settimeout(self.connect_timeout)
        upstream.connect((ip_str, port))
        upstream.settimeout(self.io_timeout)
        return upstream

    def _handle_client(self, conn: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            conn.settimeout(self.io_timeout)
            head = _read_http_head(conn)
            if head is None:
                return
            raw_head, leftover = head
            lines = raw_head.decode("latin-1").split("\r\n")
            if not lines or not lines[0]:
                _send_error(conn, 400, "Bad Request", "empty request line")
                return
            parts = lines[0].split(" ")
            if len(parts) != 3:
                _send_error(conn, 400, "Bad Request", "malformed request line")
                return
            method, target, version = parts[0].upper(), parts[1], parts[2]
            if not re.fullmatch(r"[A-Z]{3,16}", method):
                _send_error(conn, 400, "Bad Request", "invalid HTTP method")
                return
            if _CONTROL_RE.search(target):
                _send_error(conn, 400, "Bad Request", "control characters in request target")
                return
            if not version.startswith("HTTP/1."):
                _send_error(conn, 400, "Bad Request", "unsupported HTTP version")
                return

            if method == "CONNECT":
                if _CONTROL_RE.search(target) or "@" in target:
                    _send_error(conn, 403, "Forbidden", "invalid CONNECT target")
                    return
                if target.startswith("["):
                    if "]:" not in target:
                        _send_error(conn, 400, "Bad Request", "missing CONNECT port")
                        return
                    host, port_s = target[1:].split("]:", 1)
                else:
                    if ":" not in target:
                        _send_error(conn, 400, "Bad Request", "missing CONNECT port")
                        return
                    host, port_s = target.rsplit(":", 1)
                if not port_s.isdigit():
                    _send_error(conn, 400, "Bad Request", "invalid CONNECT port")
                    return
                port = int(port_s)
                ok, ips, reason = resolve_and_validate_endpoint(
                    host, port, scheme="connect", engagement=self.engagement, resolver=self.resolver,
                )
                if not ok:
                    self._record("deny", method, host, port, None, reason)
                    _send_error(conn, 403, "Forbidden", reason)
                    return
                pinned_ip = ips[0]
                try:
                    upstream = self._connect_pinned(pinned_ip, port)
                except OSError:
                    self._record("deny", method, host, port, pinned_ip, "upstream_connect_failed")
                    _send_error(conn, 502, "Bad Gateway", "upstream connection failed")
                    return
                self._record("allow", method, host, port, pinned_ip, "allowed")
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if leftover:
                    upstream.sendall(leftover)
                _relay_bidirectional(conn, upstream, io_timeout=self.io_timeout, max_bytes=self.max_tunnel_bytes)
                return

            # Plain HTTP forward proxy request (absolute-URI required).
            parsed = urlsplit(target)
            if parsed.scheme.lower() != "http" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
                self._record("deny", method, str(parsed.hostname or ""), 0, None, "invalid_proxy_uri")
                _send_error(conn, 403, "Forbidden", "only credential-free http:// absolute URIs are allowed")
                return
            host = parsed.hostname
            try:
                port = parsed.port or 80
            except ValueError:
                _send_error(conn, 400, "Bad Request", "invalid port")
                return
            ok, ips, reason = resolve_and_validate_endpoint(
                host, port, scheme="http", engagement=self.engagement, resolver=self.resolver,
            )
            if not ok:
                self._record("deny", method, host, port, None, reason)
                _send_error(conn, 403, "Forbidden", reason)
                return
            pinned_ip = ips[0]
            try:
                upstream = self._connect_pinned(pinned_ip, port)
            except OSError:
                self._record("deny", method, host, port, pinned_ip, "upstream_connect_failed")
                _send_error(conn, 502, "Bad Gateway", "upstream connection failed")
                return
            self._record("allow", method, host, port, pinned_ip, "allowed")
            origin_path = parsed.path or "/"
            if parsed.query:
                origin_path = f"{origin_path}?{parsed.query}"
            if _CONTROL_RE.search(origin_path) or any(ch.isspace() for ch in origin_path):
                _send_error(conn, 400, "Bad Request", "invalid forward request path")
                return
            fwd_lines = [f"{method} {origin_path} HTTP/1.1"]
            for header_line in lines[1:]:
                if not header_line or ":" not in header_line or _CONTROL_RE.search(header_line):
                    continue
                hname, _ = header_line.split(":", 1)
                if hname.strip().lower() in _HOP_BY_HOP_HEADERS:
                    continue
                fwd_lines.append(header_line)
            fwd_lines.append("Connection: close")
            upstream.sendall(("\r\n".join(fwd_lines) + "\r\n\r\n").encode("latin-1") + leftover)
            _relay_bidirectional(conn, upstream, io_timeout=self.io_timeout, max_bytes=self.max_tunnel_bytes)
        except OSError:
            pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass
            self._sem.release()
