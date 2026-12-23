"""Phase 4 security tests: Profile C kernel netns isolation, ScopedEgressProxy, and CIDR/SSRF scope enforcement."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import sandbox
from backend.security import network_guard, scope
from backend.vortex_backend import ExecutionManager, Store, build_plan, target_in_engagement


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    hits: list[str] = []
    mode: str = "ok"

    def do_GET(self):  # noqa: N802
        type(self).hits.append(self.path)
        if type(self).mode == "redirect":
            self.send_response(302)
            self.send_header("Location", getattr(type(self), "redirect_target", "http://169.254.169.254/"))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"vortex-phase4-ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("X-Vortex-Test", "phase4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        return


def _start_server(mode: str = "ok", redirect_target: str = ""):
    handler = type(
        f"_Handler_{mode}_{time.monotonic_ns()}",
        (_QuietHandler,),
        {"hits": [], "mode": mode, "redirect_target": redirect_target},
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, handler


def _wait_op(store: Store, op_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        op = store.get_operation(op_id)
        if op and op.get("status") not in ("started", "running"):
            return op
        time.sleep(0.05)
    raise AssertionError(f"operation {op_id} did not finish within {timeout}s")


class Phase4NetworkSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["VORTEX_DATA_DIR"] = self.tmp.name
        cfg = Path(self.tmp.name) / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        self._prev_cfg = os.environ.get("VORTEX_CONFIG_DIR")
        os.environ["VORTEX_CONFIG_DIR"] = str(cfg)
        self.store = Store(Path(self.tmp.name) / "vortex.db")

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("VORTEX_DATA_DIR", None)
        if self._prev_cfg is None:
            os.environ.pop("VORTEX_CONFIG_DIR", None)
        else:
            os.environ["VORTEX_CONFIG_DIR"] = self._prev_cfg

    def test_scope_excluded_handles_cidr_ipv6_mapped_and_trailing_dot(self):
        eng = {"excluded_targets": ["10.0.0.0/24", "fd00:dead::/32", "admin.example.test."]}
        self.assertTrue(scope.excluded("10.0.0.5", eng))
        self.assertTrue(scope.excluded("http://10.0.0.9:8080/x", eng))
        self.assertTrue(scope.excluded("::ffff:10.0.0.5", eng))
        self.assertTrue(scope.excluded("10.0.0.0/25", eng))
        self.assertTrue(scope.excluded("10.0.0.0/16", eng))  # overlapping CIDR fails closed
        self.assertFalse(scope.excluded("10.0.1.5", eng))
        self.assertTrue(scope.excluded("fd00:dead::1", eng))
        self.assertTrue(scope.excluded("[fd00:dead::42]:443", eng))
        self.assertTrue(scope.excluded("sub.admin.example.test.", eng))
        self.assertFalse(scope.excluded("notadmin.example.test", eng))

        # target_in_engagement strips trailing dots and IPv4-mapped IPv6
        scope_eng = {"targets": ["lab.example.test", "192.0.2.10"]}
        self.assertTrue(target_in_engagement("lab.example.test.", scope_eng))
        self.assertTrue(target_in_engagement("::ffff:192.0.2.10", scope_eng))

    def test_resolve_and_validate_blocks_ssrf_rebinding_round_robin_and_exclusions(self):
        eng = {
            "status": "active",
            "targets": ["app.example.test", "https://pinned.example.test:8443/"],
            "excluded_targets": ["203.0.113.0/24", "blocked.app.example.test"],
        }

        def fake_dns(ip_list):
            def _resolve(_host, port, type=0):
                return [(socket.AF_INET, type, 0, "", (ip, port)) for ip in ip_list]
            return _resolve

        # Public non-excluded IP allowed
        ok, ips, reason = network_guard.resolve_and_validate_endpoint(
            "app.example.test", 443, scheme="connect", engagement=eng, resolver=fake_dns(["93.184.216.34"])
        )
        self.assertTrue(ok, reason)
        self.assertEqual(ips, ["93.184.216.34"])

        # Metadata / reserved / private / loopback blocked when not explicitly authorized
        for bad_ip in ("169.254.169.254", "::ffff:169.254.169.254", "fd00:ec2::254", "100.100.100.200", "0.0.0.0", "127.0.0.1", "10.0.0.5", "192.168.1.1"):
            ok, _, _ = network_guard.resolve_and_validate_endpoint(
                "app.example.test", 443, scheme="connect", engagement=eng, resolver=fake_dns([bad_ip])
            )
            self.assertFalse(ok, bad_ip)

        # Round-robin DNS containing one excluded or metadata IP must reject the entire resolution
        ok, _, reason = network_guard.resolve_and_validate_endpoint(
            "app.example.test", 443, scheme="connect", engagement=eng, resolver=fake_dns(["93.184.216.34", "203.0.113.9"])
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "excluded_resolved_ip")

        # Excluded subdomain blocked
        ok, _, reason = network_guard.resolve_and_validate_endpoint(
            "blocked.app.example.test", 443, scheme="connect", engagement=eng, resolver=fake_dns(["93.184.216.34"])
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "excluded_host")

        # Pinned URL port enforced
        self.assertTrue(network_guard.resolve_and_validate_endpoint(
            "pinned.example.test", 8443, scheme="connect", engagement=eng, resolver=fake_dns(["93.184.216.34"])
        )[0])
        self.assertFalse(network_guard.resolve_and_validate_endpoint(
            "pinned.example.test", 443, scheme="connect", engagement=eng, resolver=fake_dns(["93.184.216.34"])
        )[0])

    def test_scoped_egress_proxy_enforces_scope_no_redirect_and_single_dns_lookup(self):
        allowed_srv, allowed_port, allowed_h = _start_server("ok")
        forbidden_srv, forbidden_port, forbidden_h = _start_server("ok")
        redir_srv, redir_port, _ = _start_server("redirect", f"http://127.0.0.1:{forbidden_port}/secret")
        try:
            eng = {
                "status": "active",
                "targets": [f"http://127.0.0.1:{allowed_port}/", f"http://127.0.0.1:{redir_port}/"],
                "excluded_targets": [],
            }
            with network_guard.ScopedEgressProxy(eng, use_unix_socket=False) as proxy:
                def _raw_proxy_get(url: str) -> str:
                    with socket.create_connection((proxy.host, proxy.port), timeout=5) as s:
                        s.sendall(f"GET {url} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
                        chunks: list[bytes] = []
                        while True:
                            chunk = s.recv(4096)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        return b"".join(chunks).decode("latin-1")

                resp_ok = _raw_proxy_get(f"http://127.0.0.1:{allowed_port}/hello")
                self.assertIn("200 OK", resp_ok)
                self.assertIn("vortex-phase4-ok", resp_ok)

                resp_forb = _raw_proxy_get(f"http://127.0.0.1:{forbidden_port}/secret")
                self.assertIn("403 Forbidden", resp_forb)
                self.assertEqual(forbidden_h.hits, [])

                resp_meta = _raw_proxy_get("http://169.254.169.254/latest/meta-data/")
                self.assertIn("403 Forbidden", resp_meta)

                # Redirect returned raw; proxy must NOT follow it.
                resp_redir = _raw_proxy_get(f"http://127.0.0.1:{redir_port}/go")
                self.assertIn("302", resp_redir)
                self.assertEqual(forbidden_h.hits, [])

                # CONNECT to metadata blocked.
                with socket.create_connection((proxy.host, proxy.port), timeout=5) as s:
                    s.sendall(b"CONNECT 169.254.169.254:80 HTTP/1.1\r\nHost: 169.254.169.254:80\r\n\r\n")
                    self.assertIn("403 Forbidden", s.recv(4096).decode("latin-1"))

                self.assertTrue(any(d["action"] == "allow" and d["resolved_ip"] == "127.0.0.1" for d in proxy.decisions))
                self.assertTrue(any(d["action"] == "deny" for d in proxy.decisions))

            # Single DNS lookup (IP pinning) verification.
            calls = []
            def counting_dns(host, port, type=0):
                calls.append(host)
                # Return valid IP first; poison on any second lookup (must never happen).
                ip = "127.0.0.1" if len(calls) == 1 else "169.254.169.254"
                return [(socket.AF_INET, type, 0, "", (ip, port))]

            eng_dns = {"status": "active", "targets": [f"http://localhost:{allowed_port}/"], "excluded_targets": []}
            # Use explicit literal loopback auth for DNS-pinned lookup
            with network_guard.ScopedEgressProxy(eng_dns, use_unix_socket=False, resolver=counting_dns) as proxy:
                with socket.create_connection((proxy.host, proxy.port), timeout=5) as s:
                    s.sendall(f"GET http://localhost:{allowed_port}/pin HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
                    out = s.recv(4096).decode("latin-1")
                self.assertIn("200 OK", out)
                self.assertEqual(len(calls), 1)
        finally:
            allowed_srv.shutdown(); allowed_srv.server_close()
            forbidden_srv.shutdown(); forbidden_srv.server_close()
            redir_srv.shutdown(); redir_srv.server_close()

    def test_profile_c_fails_closed_without_socket_or_backend(self):
        mgr = sandbox.IsolationManager()
        spec = {"adapter_id": "security.http.headers", "privilege": "user", "network_class": "outbound-read", "cwd": self.tmp.name}

        # Missing Unix socket fails closed even when netns_proxy is available.
        res_no_sock = mgr.prepare(["/usr/bin/curl"], spec, requested_profile=sandbox.PROFILE_C, egress_proxy_socket=None)
        self.assertFalse(res_no_sock["allowed"])
        self.assertEqual(res_no_sock["state"], sandbox.STATE_BLOCKED)

        # Missing netns_proxy backend fails closed even when a socket path is provided.
        fake_backends = {
            "container_runtime": {"available": False, "runtime": None, "state": "unavailable", "path": None, "version": None},
            "bwrap": {"available": False, "path": None, "error": "missing"},
            "unshare": {"available": False, "path": None, "pid_mount": False, "propagation_private": False, "error": "missing"},
            "prlimit": {"available": False, "path": None, "error": "missing"},
            "setpriv_no_new_privs": {"available": False, "path": None, "error": "missing"},
            "netns_proxy": {"available": False, "ip_path": None, "relay_path": None, "error": "disabled"},
            "systemd_user_scope": {"available": False, "path": None, "error": "missing"},
        }
        res_no_backend = mgr.prepare(
            ["/usr/bin/curl"], spec,
            requested_profile=sandbox.PROFILE_C,
            egress_proxy_socket="/tmp/fake.sock",
            backends=fake_backends,
        )
        self.assertFalse(res_no_backend["allowed"])
        self.assertEqual(res_no_backend["state"], sandbox.STATE_BLOCKED)

    def test_profile_c_real_kernel_netns_blocks_direct_egress_and_drops_caps(self):
        status = sandbox.isolation_status(force=True)
        if not (status["backends"].get("netns_proxy") or {}).get("available"):
            self.skipTest("netns_proxy unavailable in this kernel environment")
        self.assertEqual(status["profiles"]["C"]["state"], sandbox.STATE_ISOLATED)

        allowed_srv, allowed_port, allowed_h = _start_server("ok")
        forbidden_srv, forbidden_port, forbidden_h = _start_server("ok")
        try:
            eng = {"status": "active", "targets": [f"http://127.0.0.1:{allowed_port}/"], "excluded_targets": []}
            probe_code = (
                "import json, os, socket, urllib.request, urllib.error\n"
                "out = {}\n"
                "with open('/proc/self/status') as f:\n"
                "    st = dict(line.split(':', 1) for line in f if ':' in line)\n"
                "out['cap_eff'] = st.get('CapEff', '').strip()\n"
                "out['no_new_privs'] = st.get('NoNewPrivs', '').strip()\n"
                # 1. Authorized via HTTP_PROXY -> 200
                f"with urllib.request.urlopen('http://127.0.0.1:{allowed_port}/ok', timeout=5) as r:\n"
                "    out['allowed_proxy_status'] = r.status\n"
                # 2. Forbidden via HTTP_PROXY -> 403
                "try:\n"
                f"    urllib.request.urlopen('http://127.0.0.1:{forbidden_port}/nope', timeout=5)\n"
                "    out['forbidden_proxy_status'] = 200\n"
                "except urllib.error.HTTPError as e:\n"
                "    out['forbidden_proxy_status'] = e.code\n"
                # 3. Direct TCP to forbidden host 127.0.0.1 bypassing proxy -> kernel blocked
                "try:\n"
                f"    socket.create_connection(('127.0.0.1', {forbidden_port}), timeout=2)\n"
                "    out['direct_host_loopback'] = 'REACHED'\n"
                "except OSError as e:\n"
                "    out['direct_host_loopback'] = f'BLOCKED:{e.errno}'\n"
                # 4. Direct TCP to metadata bypassing proxy -> kernel blocked
                "try:\n"
                "    socket.create_connection(('169.254.169.254', 80), timeout=2)\n"
                "    out['direct_metadata'] = 'REACHED'\n"
                "except OSError as e:\n"
                "    out['direct_metadata'] = f'BLOCKED:{e.errno}'\n"
                "print(json.dumps(out))\n"
            )
            with network_guard.ScopedEgressProxy(eng, use_unix_socket=True) as proxy:
                mgr = sandbox.IsolationManager()
                spec = {
                    "adapter_id": "security.http.headers",
                    "privilege": "user",
                    "network_class": "outbound-read",
                    "cwd": self.tmp.name,
                    "timeout_seconds": 15,
                }
                iso = mgr.prepare(
                    [sys.executable, "-c", probe_code],
                    spec,
                    requested_profile=sandbox.PROFILE_C,
                    egress_proxy_socket=proxy.socket_path,
                )
                self.assertTrue(iso["allowed"], iso)
                self.assertEqual(iso["profile"], sandbox.PROFILE_C)
                self.assertEqual(iso["state"], sandbox.STATE_ISOLATED)
                self.assertEqual(iso["backend"], "linux-netns-proxy")

                proc = subprocess.run(iso["argv"], capture_output=True, text=True, timeout=15, shell=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                result = json.loads(proc.stdout.strip())
                self.assertEqual(result["cap_eff"], "0000000000000000")
                self.assertEqual(result["no_new_privs"], "1")
                self.assertEqual(result["allowed_proxy_status"], 200)
                self.assertEqual(result["forbidden_proxy_status"], 403)
                self.assertTrue(result["direct_host_loopback"].startswith("BLOCKED:"), result)
                self.assertTrue(result["direct_metadata"].startswith("BLOCKED:"), result)
                self.assertEqual(forbidden_h.hits, [])
                self.assertGreaterEqual(len(allowed_h.hits), 1)
                self.assertTrue(any(d["action"] == "allow" for d in proxy.decisions))
                self.assertTrue(any(d["action"] == "deny" for d in proxy.decisions))
        finally:
            allowed_srv.shutdown(); allowed_srv.server_close()
            forbidden_srv.shutdown(); forbidden_srv.server_close()

    def test_execution_manager_runs_curl_in_profile_c_with_egress_audit(self):
        if not shutil.which("curl"):
            self.skipTest("curl unavailable")
        status = sandbox.isolation_status(force=True)
        if not (status["backends"].get("netns_proxy") or {}).get("available"):
            self.skipTest("netns_proxy unavailable")

        allowed_srv, allowed_port, allowed_h = _start_server("ok")
        try:
            eng = {
                "id": "eng-phase4-curl",
                "created_at": "2026-01-01T00:00:00+00:00",
                "expires_at": "2099-01-01T00:00:00+00:00",
                "name": "Phase4 Lab",
                "authorization": "local test",
                "targets": [f"http://127.0.0.1:{allowed_port}/"],
                "classes": ["authorized-http"],
                "status": "active",
            }
            self.store.create_engagement(eng)
            plan = build_plan(self.store, f"curl http://127.0.0.1:{allowed_port}/probe", self.tmp.name, eng["id"])
            self.assertEqual(plan["status"], "planned", plan)
            self.assertEqual(plan["commands"][0]["adapter_id"], "security.http.headers")
            self.assertIn("--max-redirs", plan["commands"][0]["argv"])

            mgr = ExecutionManager(self.store)
            try:
                op = mgr.start(plan, True, plan["approval_token"])
                finished = _wait_op(self.store, op["id"])
            finally:
                mgr.shutdown()
            cmd = finished["commands"][0]
            self.assertEqual(cmd["status"], "succeeded", cmd)
            self.assertEqual(cmd["isolation"]["profile"], sandbox.PROFILE_C)
            self.assertEqual(cmd["isolation"]["state"], sandbox.STATE_ISOLATED)
            self.assertEqual(cmd["isolation"]["backend"], "linux-netns-proxy")
            self.assertIn("200 OK", cmd["stdout"])
            self.assertTrue(any(d["action"] == "allow" and d["resolved_ip"] == "127.0.0.1" for d in cmd.get("egress_audit", [])))
            self.assertGreaterEqual(len(allowed_h.hits), 1)
        finally:
            allowed_srv.shutdown(); allowed_srv.server_close()


if __name__ == "__main__":
    unittest.main()
