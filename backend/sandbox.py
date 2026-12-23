"""Managed Linux execution isolation layer between Guardian and ExecutionManager.

Provides real kernel-enforced isolation (unprivileged Linux namespaces via
``unshare``, ``bwrap`` when installed, ``prlimit`` resource limits,
``setpriv --no-new-privs``, and optional container/systemd probes) without
ever silently downgrading from isolated execution to unrestricted host
execution.

Profiles:
  A (ISOLATED_OFFLINE)    — Offline non-privileged subprocesses (userns + netns
                            + ipc/uts + pid/mount-proc when supported + prlimit
                            + no_new_privs + minimal_env). Fails closed with
                            ``BLOCKED_ISOLATION_UNAVAILABLE`` if isolation is
                            not available.
  B (RESTRICTED_HOST)     — Read-only host inspection and scoped networked
                            adapters that genuinely require host namespace
                            visibility (no_new_privs + prlimit + minimal_env).
                            Explicitly labeled ``RESTRICTED_HOST_EXECUTION``
                            (never falsely labeled ``ISOLATED``).
  C (ISOLATED_NETWORK)    — Explicitly requested networked container/bwrap
                            isolation. Fails closed unless a container/bwrap
                            backend is available.
  D (UNSANDBOXED_APPROVED)— Operator-approved privileged or host-mutating
                            adapters (e.g. apt, systemd mutate) or explicit
                            ``allow_unsandboxed=True``. Never entered silently.

Interactive operator PTYs are explicitly separated from managed subprocess
execution (``execution_surface="interactive_pty"``, ``pty_isolated=False``).
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Explicit fail-safe isolation states.
STATE_ISOLATED = "ISOLATED"
STATE_RESTRICTED_HOST = "RESTRICTED_HOST_EXECUTION"
STATE_UNSANDBOXED_APPROVED = "UNSANDBOXED_APPROVED"
STATE_BLOCKED = "BLOCKED_ISOLATION_UNAVAILABLE"

# Explicit isolation profiles.
PROFILE_A = "A"
PROFILE_B = "B"
PROFILE_C = "C"
PROFILE_D = "D"
VALID_PROFILES = (PROFILE_A, PROFILE_B, PROFILE_C, PROFILE_D)

# Adapters that inherently mutate host system state and require explicit
# operator/root approval (Profile D).
UNSANDBOXED_REQUIRED_ADAPTERS = frozenset({
    "linux.packages.apt",
    "linux.systemd.mutate",
})

# Adapters that legitimately need host PID/network/IPC namespaces to report
# real system facts (Profile B: restricted host execution, NOT isolated).
HOST_NAMESPACE_ADAPTERS = frozenset({
    "linux.process.list",
    "linux.network.interfaces",
    "linux.network.routes",
    "linux.network.sockets",
    "linux.network.ping",
    "linux.network.dns",
    "linux.network.traceroute",
    "linux.network.whois",
    "linux.network.curl",
    "linux.systemd.status",
    "linux.systemd.logs",
    "linux.journal.logs",
    "linux.diagnostics.dmesg",
    "linux.hardware.pci",
    "linux.storage.partitions",
    "linux.ssh.connection",
    "linux.http.headers",
    "linux.http.fetch",
    "linux.development.git-status",
})

# Adapters that must NEVER silently fall back if isolation is unavailable.
STRICT_ISOLATION_ADAPTERS = frozenset({
    "linux.host.tool",
    "linux.host.help",
})

# Conservative defaults for low-resource Linux desktops (Phase 8 will tune
# these dynamically through the central Resource Manager).
DEFAULT_AS_BYTES = 1024 * 1024 * 1024  # 1 GiB virtual address space
DEFAULT_CPU_SECONDS = 30
DEFAULT_NOFILE = 256
DEFAULT_FSIZE_BYTES = 64 * 1024 * 1024  # 64 MiB single file write cap
MIN_AS_BYTES = 128 * 1024 * 1024
MAX_AS_BYTES = 4 * 1024 * 1024 * 1024

_SAFE_BIN_DIRS = ("/usr/bin", "/bin", "/usr/local/bin")
_PROBE_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
_PROBE_TTL_SECONDS = 60.0
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"at": 0.0, "data": None}


def _trusted_system_binary(name: str, extra_dirs: tuple[str, ...] = ()) -> str | None:
    """Resolve an isolation wrapper binary from trusted system directories only.

    Rejects symlinks to non-regular targets, foreign non-root owners, and
    group/world-writable binaries so PATH hijacking cannot replace the wrapper.
    """
    for directory in (*_SAFE_BIN_DIRS, *extra_dirs):
        candidate = Path(directory) / name
        try:
            real = candidate.resolve(strict=True)
            info = real.stat()
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_uid != 0:
            continue
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            continue
        if not (info.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)):
            continue
        return str(real)
    return None


def _run_probe(argv: list[str], timeout: float = 3.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_PROBE_ENV,
            shell=False,
            close_fds=True,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)[:160]
    if proc.returncode == 0:
        return True, ""
    detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()
    return False, (detail[0] if detail else f"exit {proc.returncode}")[:160]


def _probe_container_runtime() -> dict[str, Any]:
    try:
        from vortex_backend import probe_executable
    except ImportError:
        from backend.vortex_backend import probe_executable
    docker = probe_executable("docker", include_version=False)
    podman = probe_executable("podman", include_version=False)
    runtime = podman if podman.get("state") == "installed" else docker if docker.get("state") == "installed" else None
    if not runtime:
        return {
            "available": False,
            "runtime": None,
            "state": "unavailable",
            "path": None,
            "version": None,
        }
    return {
        "available": True,
        "runtime": runtime.get("name"),
        "state": "installed",
        "path": runtime.get("path"),
        "version": runtime.get("version"),
    }


def probe_backends(*, force: bool = False) -> dict[str, Any]:
    """Probe real usable Linux isolation primitives (cached briefly)."""
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get("data")
        if not force and cached is not None and (now - float(_CACHE.get("at") or 0.0)) < _PROBE_TTL_SECONDS:
            return dict(cached)

    container = _probe_container_runtime()
    unshare_bin = _trusted_system_binary("unshare")
    prlimit_bin = _trusted_system_binary("prlimit")
    setpriv_bin = _trusted_system_binary("setpriv")
    ip_bin = _trusted_system_binary("ip", extra_dirs=("/usr/sbin", "/sbin"))
    bwrap_bin = _trusted_system_binary("bwrap")
    systemd_bin = _trusted_system_binary("systemd-run")
    relay_path = Path(__file__).resolve().parent / "security" / "netns_relay.py"

    bwrap_ok = False
    bwrap_err = "missing"
    if bwrap_bin:
        bwrap_ok, bwrap_err = _run_probe([
            bwrap_bin, "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--", "/bin/true",
        ])

    unshare_net_ok = False
    unshare_pid_mount_ok = False
    unshare_propagation_ok = False
    unshare_err = "missing"
    if unshare_bin:
        unshare_net_ok, unshare_err = _run_probe([
            unshare_bin, "--user", "--map-current-user", "--net", "--ipc", "--uts", "--", "/bin/true",
        ])
        if unshare_net_ok:
            unshare_pid_mount_ok, _ = _run_probe([
                unshare_bin, "--user", "--map-current-user", "--net", "--ipc", "--uts",
                "--pid", "--fork", "--mount-proc", "--", "/bin/true",
            ])
            if unshare_pid_mount_ok:
                unshare_propagation_ok, _ = _run_probe([
                    unshare_bin, "--user", "--map-current-user", "--net", "--ipc", "--uts",
                    "--pid", "--fork", "--mount-proc", "--propagation", "private", "--", "/bin/true",
                ])

    prlimit_ok = False
    prlimit_err = "missing"
    if prlimit_bin:
        prlimit_ok, prlimit_err = _run_probe([
            prlimit_bin, f"--as={DEFAULT_AS_BYTES}", "--cpu=5", f"--nofile={DEFAULT_NOFILE}",
            f"--fsize={DEFAULT_FSIZE_BYTES}", "--", "/bin/true",
        ])

    setpriv_ok = False
    setpriv_err = "missing"
    if setpriv_bin:
        setpriv_ok, setpriv_err = _run_probe([setpriv_bin, "--no-new-privs", "--", "/bin/true"])

    # Profile C real kernel-enforced network isolation probe:
    # unshare --user --map-root-user --net + bring up isolated lo + drop ALL
    # Linux capabilities before execve (mapping only our own UID -> 0 inside
    # the userns, never host root).
    netns_proxy_ok = False
    netns_proxy_err = "missing unshare/ip/setpriv/netns_relay"
    if unshare_bin and ip_bin and setpriv_bin and relay_path.is_file():
        netns_proxy_ok, netns_proxy_err = _run_probe([
            unshare_bin, "--user", "--map-root-user", "--net", "--",
            "/bin/sh", "-c",
            f'"{ip_bin}" link set lo up && "{setpriv_bin}" --no-new-privs --bounding-set=-all --inh-caps=-all --ambient-caps=-all -- /bin/true',
        ])

    systemd_ok = False
    systemd_err = "missing"
    if systemd_bin:
        systemd_ok, systemd_err = _run_probe([systemd_bin, "--user", "--scope", "--quiet", "/bin/true"])

    result = {
        "container_runtime": container,
        "bwrap": {"available": bwrap_ok, "path": bwrap_bin, "error": None if bwrap_ok else bwrap_err},
        "unshare": {
            "available": unshare_net_ok,
            "path": unshare_bin,
            "pid_mount": unshare_pid_mount_ok,
            "propagation_private": unshare_propagation_ok,
            "error": None if unshare_net_ok else unshare_err,
        },
        "prlimit": {"available": prlimit_ok, "path": prlimit_bin, "error": None if prlimit_ok else prlimit_err},
        "setpriv_no_new_privs": {"available": setpriv_ok, "path": setpriv_bin, "error": None if setpriv_ok else setpriv_err},
        "netns_proxy": {
            "available": netns_proxy_ok,
            "ip_path": ip_bin,
            "relay_path": str(relay_path) if relay_path.is_file() else None,
            "error": None if netns_proxy_ok else netns_proxy_err,
        },
        "systemd_user_scope": {"available": systemd_ok, "path": systemd_bin, "error": None if systemd_ok else systemd_err},
    }
    with _CACHE_LOCK:
        _CACHE["at"] = now
        _CACHE["data"] = result
    return dict(result)


def invalidate_probe_cache() -> None:
    with _CACHE_LOCK:
        _CACHE["at"] = 0.0
        _CACHE["data"] = None


def pty_separation_info() -> dict[str, Any]:
    """Explicit separation metadata for interactive operator PTY shells."""
    return {
        "execution_surface": "interactive_pty",
        "isolated": False,
        "isolation_state": STATE_UNSANDBOXED_APPROVED,
        "note": "Interactive operator PTYs run with minimal_env and scrollback caps outside subprocess isolation so local workflows remain usable.",
    }


def _file_has_elevated_bits(path: str) -> bool:
    """True when an executable uses setuid/setgid (which no_new_privs suppresses)."""
    try:
        info = os.stat(path)
    except OSError:
        return False
    return bool(info.st_mode & (stat.S_ISUID | stat.S_ISGID))


def _clamp_limits(spec: dict[str, Any]) -> dict[str, int]:
    timeout_s = spec.get("timeout_seconds")
    try:
        cpu = int(timeout_s) + 5 if timeout_s is not None else DEFAULT_CPU_SECONDS
    except (TypeError, ValueError):
        cpu = DEFAULT_CPU_SECONDS
    cpu = max(5, min(cpu, 300))

    raw_mem = spec.get("max_memory_bytes")
    try:
        as_bytes = int(raw_mem) if raw_mem is not None else DEFAULT_AS_BYTES
    except (TypeError, ValueError):
        as_bytes = DEFAULT_AS_BYTES
    as_bytes = max(MIN_AS_BYTES, min(as_bytes, MAX_AS_BYTES))

    raw_nofile = spec.get("max_nofile")
    try:
        nofile = int(raw_nofile) if raw_nofile is not None else DEFAULT_NOFILE
    except (TypeError, ValueError):
        nofile = DEFAULT_NOFILE
    nofile = max(32, min(nofile, 4096))

    raw_fsize = spec.get("max_fsize_bytes")
    try:
        fsize = int(raw_fsize) if raw_fsize is not None else DEFAULT_FSIZE_BYTES
    except (TypeError, ValueError):
        fsize = DEFAULT_FSIZE_BYTES
    fsize = max(1024 * 1024, min(fsize, 1024 * 1024 * 1024))

    return {
        "as_bytes": as_bytes,
        "cpu_seconds": cpu,
        "nofile": nofile,
        "fsize_bytes": fsize,
    }


def _prlimit_prefix(prlimit_bin: str, limits: dict[str, int]) -> list[str]:
    return [
        prlimit_bin,
        f"--as={limits['as_bytes']}",
        f"--cpu={limits['cpu_seconds']}",
        f"--nofile={limits['nofile']}",
        f"--fsize={limits['fsize_bytes']}",
        "--",
    ]


def wrap_with_no_new_privs(argv: list[str]) -> tuple[list[str], list[str]]:
    """Wrap a long-lived helper (e.g. llamafile/gguf) with setpriv --no-new-privs.

    Does NOT impose tight RLIMIT_AS so mmap-backed model weights continue to
    load cleanly. ``setpriv`` execs in place, preserving the child PID.
    """
    setpriv_bin = _trusted_system_binary("setpriv")
    if not setpriv_bin:
        return list(argv), ["minimal_env", "start_new_session", "close_fds"]
    info = probe_backends()
    if not info["setpriv_no_new_privs"]["available"]:
        return list(argv), ["minimal_env", "start_new_session", "close_fds"]
    return [setpriv_bin, "--no-new-privs", "--", *argv], ["no_new_privs", "minimal_env", "start_new_session", "close_fds"]


class IsolationManager:
    """Single authoritative Linux isolation layer between Guardian and ExecutionManager."""

    def select_profile(
        self,
        spec: dict[str, Any],
        *,
        allow_unsandboxed: bool = False,
        requested_profile: str | None = None,
    ) -> str:
        adapter_id = str(spec.get("adapter_id") or "")
        privilege = str(spec.get("privilege") or "user")
        network_class = str(spec.get("network_class") or "unknown")

        if privilege == "root-required" or adapter_id in UNSANDBOXED_REQUIRED_ADAPTERS:
            return PROFILE_D

        if requested_profile in VALID_PROFILES:
            # Never allow callers to request Profile D silently without approval.
            if requested_profile == PROFILE_D:
                return PROFILE_D if allow_unsandboxed else PROFILE_A
            if requested_profile == PROFILE_C:
                return PROFILE_C
            if requested_profile == PROFILE_A:
                return PROFILE_A
            # Profile B may only be honored when host namespaces or network are required.
            if requested_profile == PROFILE_B and (
                adapter_id in HOST_NAMESPACE_ADAPTERS
                or adapter_id.startswith("security.")
                or network_class != "no-network"
            ):
                return PROFILE_B

        if adapter_id in STRICT_ISOLATION_ADAPTERS:
            return PROFILE_A

        if adapter_id in HOST_NAMESPACE_ADAPTERS or adapter_id.startswith("security."):
            return PROFILE_B

        if network_class not in ("no-network", ""):
            return PROFILE_B

        return PROFILE_A

    def _result(
        self,
        *,
        allowed: bool,
        argv: list[str],
        profile: str,
        state: str,
        backend: str,
        controls: list[str],
        limits: dict[str, int],
        downgraded: bool,
        reason: str,
    ) -> dict[str, Any]:
        return {
            "allowed": bool(allowed),
            "argv": list(argv),
            "profile": profile,
            "state": state,
            "backend": backend,
            "controls": list(controls),
            "limits": dict(limits),
            "downgraded": bool(downgraded),
            "reason": str(reason),
            "execution_surface": "managed_subprocess",
        }

    def prepare(
        self,
        execution_argv: list[str],
        spec: dict[str, Any],
        *,
        allow_unsandboxed: bool = False,
        privileged_approved: bool = False,
        allow_restricted_fallback: bool = False,
        requested_profile: str | None = None,
        egress_proxy_socket: str | None = None,
        backends: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Wrap ``execution_argv`` according to its deterministic isolation profile.

        Never silently downgrades from isolated execution to unrestricted host
        execution.
        """
        if not execution_argv:
            return self._result(
                allowed=False,
                argv=[],
                profile=PROFILE_A,
                state=STATE_BLOCKED,
                backend="none",
                controls=[],
                limits={},
                downgraded=False,
                reason="empty command argv cannot be executed",
            )

        info = backends if backends is not None else probe_backends()
        limits = _clamp_limits(spec)
        profile = self.select_profile(
            spec,
            allow_unsandboxed=allow_unsandboxed,
            requested_profile=requested_profile,
        )
        adapter_id = str(spec.get("adapter_id") or "")
        strict = adapter_id in STRICT_ISOLATION_ADAPTERS or not allow_restricted_fallback
        cwd = spec.get("cwd")

        # Profile D: explicit privileged/unsandboxed approval only.
        if profile == PROFILE_D:
            if not (privileged_approved or allow_unsandboxed):
                return self._result(
                    allowed=False,
                    argv=[],
                    profile=PROFILE_D,
                    state=STATE_BLOCKED,
                    backend="none",
                    controls=[],
                    limits=limits,
                    downgraded=False,
                    reason="Profile D unsandboxed execution requires explicit operator or OS-authenticated approval",
                )
            return self._result(
                allowed=True,
                argv=list(execution_argv),
                profile=PROFILE_D,
                state=STATE_UNSANDBOXED_APPROVED,
                backend="unsandboxed",
                controls=["minimal_env", "start_new_session", "close_fds", "timeout", "output_cap"],
                limits=limits,
                downgraded=True,
                reason="Explicitly approved host execution (privileged/mutating adapter or operator override).",
            )

        # Profile C: kernel-enforced isolated network namespace + Unix-socket
        # scoped egress proxy relay. Fails closed unless BOTH the netns_proxy
        # backend AND an active host-side ScopedEgressProxy socket are supplied.
        if profile == PROFILE_C:
            netns_info = info.get("netns_proxy") or {}
            unshare_info = info.get("unshare") or {}
            setpriv_info = info.get("setpriv_no_new_privs") or {}
            prlimit_info = info.get("prlimit") or {}
            relay_path = netns_info.get("relay_path")
            ip_path = netns_info.get("ip_path")
            if (
                egress_proxy_socket
                and netns_info.get("available")
                and unshare_info.get("path")
                and setpriv_info.get("path")
                and ip_path
                and relay_path
            ):
                unshare_argv = [
                    unshare_info["path"],
                    "--user",
                    "--map-root-user",
                    "--net",
                    "--ipc",
                    "--uts",
                ]
                controls = [
                    "minimal_env",
                    "start_new_session",
                    "close_fds",
                    "timeout",
                    "output_cap",
                    "userns",
                    "netns",
                    "ipcns",
                    "utsns",
                    "scoped_egress_proxy",
                    "ip_pinning",
                    "dns_rebinding_guard",
                    "metadata_block",
                    "no_new_privs",
                    "caps_dropped",
                ]
                if unshare_info.get("pid_mount"):
                    unshare_argv.extend(["--pid", "--fork", "--mount-proc"])
                    controls.extend(["pidns", "mountns"])
                    if unshare_info.get("propagation_private"):
                        unshare_argv.extend(["--propagation", "private"])
                        controls.append("private_mounts")
                relay_argv = [
                    sys.executable,
                    "-I",
                    relay_path,
                    "--socket",
                    str(egress_proxy_socket),
                    "--ip",
                    ip_path,
                    "--setpriv",
                    setpriv_info["path"],
                ]
                if prlimit_info.get("available") and prlimit_info.get("path"):
                    relay_argv.extend([
                        "--prlimit",
                        prlimit_info["path"],
                        str(limits["as_bytes"]),
                        str(limits["cpu_seconds"]),
                        str(limits["nofile"]),
                        str(limits["fsize_bytes"]),
                    ])
                    controls.append("prlimit")
                relay_argv.extend(["--", *execution_argv])
                return self._result(
                    allowed=True,
                    argv=[*unshare_argv, "--", *relay_argv],
                    profile=PROFILE_C,
                    state=STATE_ISOLATED,
                    backend="linux-netns-proxy",
                    controls=controls,
                    limits=limits,
                    downgraded=False,
                    reason=(
                        "Isolated network namespace with zero direct egress; outbound HTTP(S) "
                        "is enforced by host-side ScopedEgressProxy with IP pinning, DNS-rebinding "
                        "protection, metadata blocking, and all Linux capabilities dropped."
                    ),
                )
            if not egress_proxy_socket and netns_info.get("available"):
                return self._result(
                    allowed=False,
                    argv=[],
                    profile=PROFILE_C,
                    state=STATE_BLOCKED,
                    backend="none",
                    controls=[],
                    limits=limits,
                    downgraded=False,
                    reason="Profile C isolated-network execution requires an active ScopedEgressProxy Unix socket; refusing direct egress.",
                )
            detail = netns_info.get("error") or "netns_proxy unavailable"
            return self._result(
                allowed=False,
                argv=[],
                profile=PROFILE_C,
                state=STATE_BLOCKED,
                backend="none",
                controls=[],
                limits=limits,
                downgraded=False,
                reason=f"Profile C isolated-network backend is unavailable ({detail}); refusing silent downgrade.",
            )

        # Profile A: real offline OS isolation (prefer bwrap, else unshare namespaces).
        if profile == PROFILE_A:
            prlimit_info = info["prlimit"]
            setpriv_info = info["setpriv_no_new_privs"]
            inner = list(execution_argv)
            controls = ["minimal_env", "start_new_session", "close_fds", "timeout", "output_cap"]

            if setpriv_info["available"] and setpriv_info["path"] and not _file_has_elevated_bits(execution_argv[0]):
                inner = [setpriv_info["path"], "--no-new-privs", "--", *inner]
                controls.append("no_new_privs")
            if prlimit_info["available"] and prlimit_info["path"]:
                inner = [*_prlimit_prefix(prlimit_info["path"], limits), *inner]
                controls.append("prlimit")

            if info["bwrap"]["available"] and info["bwrap"]["path"]:
                bwrap_argv = [
                    info["bwrap"]["path"],
                    "--unshare-all",
                    "--die-with-parent",
                    "--new-session",
                    "--ro-bind", "/", "/",
                    "--dev", "/dev",
                    "--proc", "/proc",
                    "--tmpfs", "/tmp",
                ]
                if isinstance(cwd, str) and cwd:
                    real_cwd = os.path.realpath(cwd)
                    # --tmpfs /tmp hides host /tmp; if cwd lives inside /tmp,
                    # bind only that directory read-only so --chdir succeeds
                    # without exposing the rest of host /tmp.
                    if real_cwd.startswith("/tmp/") and os.path.isdir(real_cwd):
                        bwrap_argv.extend(["--ro-bind", real_cwd, real_cwd])
                    bwrap_argv.extend(["--chdir", real_cwd])
                bwrap_argv.extend(["--", *inner])
                controls.extend(["userns", "netns", "pidns", "mountns", "ipcns", "utsns", "ro_root"])
                return self._result(
                    allowed=True,
                    argv=bwrap_argv,
                    profile=PROFILE_A,
                    state=STATE_ISOLATED,
                    backend="bwrap",
                    controls=controls,
                    limits=limits,
                    downgraded=False,
                    reason="Isolated offline execution via bubblewrap namespaces and read-only root.",
                )

            if info["unshare"]["available"] and info["unshare"]["path"]:
                unshare_argv = [
                    info["unshare"]["path"],
                    "--user",
                    "--map-current-user",
                    "--net",
                    "--ipc",
                    "--uts",
                ]
                controls.extend(["userns", "netns", "ipcns", "utsns"])
                if info["unshare"].get("pid_mount"):
                    unshare_argv.extend(["--pid", "--fork", "--mount-proc"])
                    controls.extend(["pidns", "mountns"])
                    if info["unshare"].get("propagation_private"):
                        unshare_argv.extend(["--propagation", "private"])
                        controls.append("private_mounts")
                unshare_argv.extend(["--", *inner])
                return self._result(
                    allowed=True,
                    argv=unshare_argv,
                    profile=PROFILE_A,
                    state=STATE_ISOLATED,
                    backend="linux-namespaces",
                    controls=controls,
                    limits=limits,
                    downgraded=False,
                    reason="Isolated offline execution via unprivileged Linux user, network, IPC, UTS, and PID namespaces.",
                )

            # Isolation backend unavailable: NEVER silently downgrade!
            if strict:
                detail = info["unshare"].get("error") or info["bwrap"].get("error") or "no namespace backend"
                return self._result(
                    allowed=False,
                    argv=[],
                    profile=PROFILE_A,
                    state=STATE_BLOCKED,
                    backend="none",
                    controls=[],
                    limits=limits,
                    downgraded=False,
                    reason=f"Profile A isolation is unavailable ({detail}); refusing silent downgrade to host execution.",
                )

            return self._result(
                allowed=True,
                argv=inner,
                profile=PROFILE_A,
                state=STATE_RESTRICTED_HOST,
                backend="restricted-host",
                controls=controls,
                limits=limits,
                downgraded=True,
                reason="Operator explicitly permitted restricted host fallback because namespace isolation was unavailable.",
            )

        # Profile B: restricted host execution (host namespaces intentionally visible).
        inner = list(execution_argv)
        controls = ["minimal_env", "start_new_session", "close_fds", "timeout", "output_cap"]
        prlimit_info = info["prlimit"]
        setpriv_info = info["setpriv_no_new_privs"]
        if setpriv_info["available"] and setpriv_info["path"] and not _file_has_elevated_bits(execution_argv[0]):
            inner = [setpriv_info["path"], "--no-new-privs", "--", *inner]
            controls.append("no_new_privs")
        if prlimit_info["available"] and prlimit_info["path"]:
            inner = [*_prlimit_prefix(prlimit_info["path"], limits), *inner]
            controls.append("prlimit")
        missing = []
        if "no_new_privs" not in controls:
            missing.append("no_new_privs")
        if "prlimit" not in controls:
            missing.append("prlimit")
        reason = (
            "Restricted host execution (host namespaces required by adapter; not network-isolated)."
            if not missing
            else f"Restricted host execution without {', '.join(missing)} (host namespaces required by adapter)."
        )
        return self._result(
            allowed=True,
            argv=inner,
            profile=PROFILE_B,
            state=STATE_RESTRICTED_HOST,
            backend="restricted-host",
            controls=controls,
            limits=limits,
            downgraded=bool(missing),
            reason=reason,
        )


def isolation_status(*, force: bool = False) -> dict[str, Any]:
    """Report honest OS isolation and container runtime availability."""
    info = probe_backends(force=force)
    container = info["container_runtime"]
    bwrap_ok = bool(info["bwrap"]["available"])
    unshare_ok = bool(info["unshare"]["available"])

    if bwrap_ok:
        available = True
        runtime = "bwrap"
        state = "installed"
        path = info["bwrap"]["path"]
        message = "Bubblewrap namespace isolation is active for Profile A offline subprocesses."
    elif unshare_ok:
        available = True
        runtime = "linux-namespaces"
        state = "installed"
        path = info["unshare"]["path"]
        message = "Unprivileged Linux namespace isolation (unshare + prlimit + no_new_privs) is active for Profile A offline subprocesses."
    elif container.get("available"):
        available = True
        runtime = container.get("runtime")
        state = "installed"
        path = container.get("path")
        message = "A container runtime is installed. Vortex Terminal does not start unreviewed images or grant host privileges to sandboxes."
    else:
        available = False
        runtime = None
        state = "unavailable"
        path = None
        message = "No Linux isolation backend (bwrap, unshare userns, Podman, or Docker) is usable. Profile A execution fails closed."

    return {
        "available": available,
        "runtime": runtime,
        "state": state,
        "version": container.get("version"),
        "path": path,
        "message": message,
        "container_runtime": container,
        "backends": {
            "bwrap": info["bwrap"],
            "unshare": info["unshare"],
            "prlimit": info["prlimit"],
            "setpriv_no_new_privs": info["setpriv_no_new_privs"],
            "netns_proxy": info.get("netns_proxy") or {"available": False},
            "systemd_user_scope": info["systemd_user_scope"],
        },
        "profiles": {
            PROFILE_A: {"name": "ISOLATED_OFFLINE", "state": STATE_ISOLATED if (bwrap_ok or unshare_ok) else STATE_BLOCKED},
            PROFILE_B: {"name": "RESTRICTED_HOST", "state": STATE_RESTRICTED_HOST},
            PROFILE_C: {
                "name": "ISOLATED_NETWORK",
                "state": STATE_ISOLATED if (info.get("netns_proxy") or {}).get("available") else STATE_BLOCKED,
            },
            PROFILE_D: {"name": "UNSANDBOXED_APPROVED", "state": STATE_UNSANDBOXED_APPROVED},
        },
        "pty_separation": pty_separation_info(),
    }
