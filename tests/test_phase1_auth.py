"""Phase 1 security tests: mandatory sidecar auth, transport hardening, and secret protection."""
from __future__ import annotations

import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from backend import vortex_backend as vtx_backend
from backend.providers import keys as prov_keys
from backend.vortex_backend import (
    AuthRateLimiter,
    BoundedThreadingHTTPServer,
    ExecutionManager,
    SessionManager,
    Store,
    VortexHandler,
)
from backend.workspace import Workspace
from cli import vortex as cli

ROOT = Path(__file__).resolve().parents[1]


class Phase1AuthUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_token_validation_and_generation(self):
        token = vtx_backend.generate_sidecar_token()
        self.assertGreaterEqual(len(token), 32)
        self.assertEqual(vtx_backend.validate_sidecar_token(token), token)
        for bad in (None, "", "short", "a" * 31, "a" * 257, "a" * 32 + "\n", "a" * 20 + " " + "b" * 20):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    vtx_backend.validate_sidecar_token(bad)

    def test_runtime_metadata_splits_token_and_enforces_owner_only(self):
        rt_dir = self.root / "rt"
        token = vtx_backend.generate_sidecar_token()
        meta_path = vtx_backend.write_runtime_metadata("127.0.0.1", 8765, token, runtime_dir=rt_dir)
        token_path = rt_dir / "sidecar.token"

        self.assertEqual(stat.S_IMODE(rt_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(meta_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)

        meta_raw = meta_path.read_text(encoding="utf-8")
        self.assertNotIn(token, meta_raw)
        meta = json.loads(meta_raw)
        self.assertNotIn("token", meta)
        self.assertEqual(meta["token_file"], "sidecar.token")
        self.assertEqual(meta["token_fingerprint"], vtx_backend.token_fingerprint(token))
        self.assertTrue(meta["auth_required"])
        self.assertEqual(token_path.read_text(encoding="utf-8").strip(), token)

        vtx_backend.remove_runtime_metadata(meta_path)
        self.assertFalse(meta_path.exists())
        self.assertFalse(token_path.exists())

    def test_runtime_metadata_rejects_symlink_dir_and_token_file(self):
        real_dir = self.root / "real"
        real_dir.mkdir(mode=0o700)
        link_dir = self.root / "link"
        link_dir.symlink_to(real_dir)
        token = vtx_backend.generate_sidecar_token()
        with self.assertRaises(PermissionError):
            vtx_backend.write_runtime_metadata("127.0.0.1", 8765, token, runtime_dir=link_dir)

        victim = self.root / "victim"
        victim.write_text("do-not-overwrite", encoding="utf-8")
        (real_dir / "sidecar.token").symlink_to(victim)
        with self.assertRaises(PermissionError):
            vtx_backend.write_runtime_metadata("127.0.0.1", 8765, token, runtime_dir=real_dir)

    def test_validate_bind_security_requires_auth_and_tls(self):
        strong = "s" * 40
        for host in ("127.0.0.1", "localhost", "::1"):
            with self.assertRaises(ValueError):
                vtx_backend.validate_bind_security(host, None)
            with self.assertRaises(ValueError):
                vtx_backend.validate_bind_security(host, "weak")
            vtx_backend.validate_bind_security(host, strong)

        # Non-loopback refuses plain HTTP unless explicitly terminated upstream.
        with self.assertRaises(ValueError):
            vtx_backend.validate_bind_security("0.0.0.0", strong)
        with self.assertRaises(ValueError):
            vtx_backend.validate_bind_security("192.0.2.5", strong)
        vtx_backend.validate_bind_security("0.0.0.0", strong, allow_terminated_tls=True)

        # Partial TLS configuration is rejected.
        cert = self.root / "cert.pem"
        key = self.root / "key.pem"
        cert.write_text("dummy", encoding="utf-8")
        key.write_text("dummy", encoding="utf-8")
        os.chmod(key, 0o600)
        with self.assertRaises(ValueError):
            vtx_backend.validate_bind_security("127.0.0.1", strong, tls_cert=str(cert))
        with self.assertRaises(ValueError):
            vtx_backend.validate_bind_security("127.0.0.1", strong, tls_key=str(key))

        # World-readable TLS key is rejected.
        os.chmod(key, 0o644)
        with self.assertRaises(ValueError):
            vtx_backend.validate_bind_security("0.0.0.0", strong, tls_cert=str(cert), tls_key=str(key))
        os.chmod(key, 0o600)
        vtx_backend.validate_bind_security("0.0.0.0", strong, tls_cert=str(cert), tls_key=str(key))

        # Symlink TLS key is rejected.
        key_link = self.root / "key-link.pem"
        key_link.symlink_to(key)
        with self.assertRaises(ValueError):
            vtx_backend.validate_bind_security("0.0.0.0", strong, tls_cert=str(cert), tls_key=str(key_link))

    def test_auth_rate_limiter_bounds_and_lockout(self):
        limiter = AuthRateLimiter(max_cred_failures=3, max_unauth_requests=5, window_seconds=60, lockout_seconds=30, max_clients=16)
        self.assertEqual(limiter.check("10.0.0.1"), (True, 0))
        self.assertEqual(limiter.record_failure("10.0.0.1", credential_supplied=True)[0], False)
        self.assertEqual(limiter.record_failure("10.0.0.1", credential_supplied=True)[0], False)
        locked, retry_after, count = limiter.record_failure("10.0.0.1", credential_supplied=True)
        self.assertTrue(locked)
        self.assertGreaterEqual(retry_after, 1)
        self.assertEqual(count, 3)
        self.assertFalse(limiter.check("10.0.0.1")[0])
        # Other clients remain unaffected.
        self.assertTrue(limiter.check("10.0.0.2")[0])
        # Bounded map eviction.
        for i in range(40):
            limiter.record_failure(f"198.51.100.{i}", credential_supplied=True)
        self.assertLessEqual(len(limiter._cred_failures), 16)

    def test_cli_remote_request_requires_strong_token_and_valid_scheme(self):
        with patch.object(cli.urllib.request, "build_opener") as opener:
            with self.assertRaisesRegex(ValueError, "capability token"):
                cli.remote_request({"host": "127.0.0.1", "port": 8765}, "/api/health")
            with self.assertRaisesRegex(ValueError, "capability token"):
                cli.remote_request({"host": "127.0.0.1", "port": 8765, "token": "short"}, "/api/health")
            with self.assertRaisesRegex(ValueError, "scheme"):
                cli.remote_request({"host": "127.0.0.1", "port": 8765, "scheme": "ftp", "token": "t" * 40}, "/api/health")
        opener.assert_not_called()

    def test_provider_keys_env_safety_and_redaction(self):
        env_dir = self.root / "cfg"
        env_dir.mkdir(mode=0o700)
        separate_dir = self.root / "env-files"
        separate_dir.mkdir(mode=0o700)
        env_file = separate_dir / "test.env"
        env_file.write_text("GROQ_API_KEY=gsk_testvalue1234567890abcdef\nOPENCODE_API_KEY=short\n", encoding="utf-8")
        prov_keys.invalidate_cache()
        try:
            with patch.dict(os.environ, {"VORTEX_ENV_FILE": str(env_file), "VORTEX_CONFIG_DIR": str(env_dir)}, clear=False):
                os.environ.pop("GROQ_API_KEY", None)
                os.environ.pop("OPENCODE_API_KEY", None)
                # 0644 .env must be ignored.
                os.chmod(env_file, 0o644)
                prov_keys.invalidate_cache()
                self.assertIsNone(prov_keys.get_key("GROQ_API_KEY"))

                # Symlink .env must be ignored.
                link_env = env_dir / "link.env"
                link_env.symlink_to(env_file)
                os.chmod(env_file, 0o600)
                with patch.dict(os.environ, {"VORTEX_ENV_FILE": str(link_env)}, clear=False):
                    prov_keys.invalidate_cache()
                    self.assertIsNone(prov_keys.get_key("GROQ_API_KEY"))

                # 0600 regular .env loads cleanly.
                prov_keys.invalidate_cache()
                self.assertEqual(prov_keys.get_key("GROQ_API_KEY"), "gsk_testvalue1234567890abcdef")
                # Short 5-char secret must NOT clobber ordinary text.
                self.assertEqual(prov_keys.redact_secrets("a short sentence"), "a short sentence")
                samples = [
                    ("sk-ant-api03-abcdefghijklmnopqrstuvwx", "[REDACTED_ANTHROPIC_KEY]"),
                    ("ghp_1234567890abcdefghijklmnopqrst", "[REDACTED_GITHUB_TOKEN]"),
                    ("github_pat_11AAAAAA00000000000000000000000", "[REDACTED_GITHUB_TOKEN]"),
                    ("hf_1234567890abcdefghijklmnopqrst", "[REDACTED_HF_TOKEN]"),
                    ("AKIAIOSFODNN7EXAMPLE", "[REDACTED_AWS_KEY]"),
                    ("xoxb-1234567890-1234567890-abcdef", "[REDACTED_SLACK_TOKEN]"),
                ]
                for secret, marker in samples:
                    redacted = prov_keys.redact_secrets(f"leaked={secret}")
                    self.assertNotIn(secret, redacted)
                    self.assertIn(marker, redacted)
        finally:
            prov_keys.invalidate_cache()


class Phase1AuthHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        os.environ["VORTEX_DATA_DIR"] = str(self.root / "data")
        self._prev_cfg = os.environ.get("VORTEX_CONFIG_DIR")
        cfg = self.root / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        os.environ["VORTEX_CONFIG_DIR"] = str(cfg)
        self.rt_dir = self.root / "runtime"
        self.store = Store(self.root / "data" / "vortex.db")
        handler = VortexHandler
        handler.store = self.store
        handler.executor = ExecutionManager(self.store)
        handler.sessions = SessionManager(self.store, idle_seconds=60)
        handler.workspace = Workspace(self.store)
        handler.executor.workspace = handler.workspace
        handler.frontend = ROOT / "frontend"
        handler.token = None
        handler.allow_remote_host = False
        self.handler = handler
        self.token = vtx_backend.generate_sidecar_token()
        self.server = BoundedThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.token = self.token
        self.server.runtime_file = vtx_backend.write_runtime_metadata("127.0.0.1", self.server.server_port, self.token, runtime_dir=self.rt_dir)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.handler.executor.shutdown()
        self.handler.sessions.shutdown()
        vtx_backend.remove_runtime_metadata(self.server.runtime_file)
        self.tmp.cleanup()
        os.environ.pop("VORTEX_DATA_DIR", None)
        if self._prev_cfg is None:
            os.environ.pop("VORTEX_CONFIG_DIR", None)
        else:
            os.environ["VORTEX_CONFIG_DIR"] = self._prev_cfg

    def _raw(self, method, path, *, body=None, headers=None, base=None):
        req = urllib.request.Request((base or self.base) + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.headers, exc.read()
            finally:
                exc.close()

    def test_auth_lifecycle_status_logout_revoke_all_and_rotate(self):
        # Issue two sessions.
        def mint():
            status, headers, _ = self._raw(
                "POST", "/api/auth/session", body=b"{}",
                headers={"Content-Type": "application/json", "X-Vortex-Token": self.token},
            )
            self.assertEqual(status, 200)
            return headers["Set-Cookie"].split(";", 1)[0]

        cookie1 = mint()
        cookie2 = mint()

        status, _, body = self._raw("GET", "/api/auth/status", headers={"Cookie": cookie1})
        self.assertEqual(status, 200)
        info = json.loads(body)
        self.assertEqual(info["auth_method"], "session")
        self.assertEqual(info["active_sessions"], 2)
        self.assertEqual(info["token_fingerprint"], vtx_backend.token_fingerprint(self.token))
        self.assertNotIn(self.token, body.decode("utf-8"))

        # Session cookie cannot call revoke-all or rotate.
        for route in ("/api/auth/revoke-all", "/api/auth/rotate"):
            st, _, _ = self._raw("POST", route, body=b"{}", headers={"Content-Type": "application/json", "Cookie": cookie1})
            self.assertEqual(st, 401, route)

        # Logout revokes only cookie1.
        st, hdrs, _ = self._raw("POST", "/api/auth/logout", body=b"{}", headers={"Content-Type": "application/json", "Cookie": cookie1})
        self.assertEqual(st, 200)
        self.assertIn("Max-Age=0", hdrs.get("Set-Cookie", ""))
        self.assertEqual(self._raw("GET", "/api/auth/status", headers={"Cookie": cookie1})[0], 401)
        self.assertEqual(self._raw("GET", "/api/auth/status", headers={"Cookie": cookie2})[0], 200)

        # Revoke-all with capability clears cookie2.
        st, _, body = self._raw(
            "POST", "/api/auth/revoke-all", body=b"{}",
            headers={"Content-Type": "application/json", "X-Vortex-Token": self.token},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["sessions_revoked"], 1)
        self.assertEqual(self._raw("GET", "/api/auth/status", headers={"Cookie": cookie2})[0], 401)

        # Rotate token revokes newly issued sessions and rewrites sidecar.token / sidecar.json.
        cookie3 = mint()
        old_token = self.token
        st, _, body = self._raw(
            "POST", "/api/auth/rotate", body=b"{}",
            headers={"Content-Type": "application/json", "X-Vortex-Token": old_token},
        )
        self.assertEqual(st, 200)
        rotated = json.loads(body)
        new_token = rotated["new_token"]
        self.assertNotEqual(new_token, old_token)
        self.assertEqual(rotated["sessions_revoked"], 1)
        self.assertEqual(self._raw("GET", "/api/auth/status", headers={"X-Vortex-Token": old_token})[0], 401)
        self.assertEqual(self._raw("GET", "/api/auth/status", headers={"Cookie": cookie3})[0], 401)
        self.assertEqual(self._raw("GET", "/api/auth/status", headers={"X-Vortex-Token": new_token})[0], 200)
        self.assertEqual((self.rt_dir / "sidecar.token").read_text(encoding="utf-8").strip(), new_token)
        self.assertNotIn(new_token, (self.rt_dir / "sidecar.json").read_text(encoding="utf-8"))

        # Audit trail records fingerprints, never raw tokens.
        with self.store.connect() as db:
            rows = [dict(r) for r in db.execute("SELECT event_type, payload_json FROM audit_events ORDER BY sequence")]
        audit_text = json.dumps(rows)
        self.assertTrue(self.store.verify_audit()["valid"])
        self.assertIn("auth_token_rotated", audit_text)
        self.assertNotIn(old_token, audit_text)
        self.assertNotIn(new_token, audit_text)

    def test_rate_limiting_returns_429_and_audits_without_leaking_secret(self):
        secret_guess = "bad-credential-" + ("z" * 32)
        last_status = None
        last_headers = None
        for _ in range(vtx_backend.AUTH_RATE_MAX_CRED_FAILURES):
            last_status, last_headers, _ = self._raw(
                "GET", "/api/health", headers={"X-Vortex-Token": secret_guess},
            )
        self.assertEqual(last_status, 429)
        self.assertTrue(int(last_headers.get("Retry-After", "0")) >= 1)
        # Even the correct token is blocked until lockout expires (or cleared).
        self.assertEqual(self._raw("GET", "/api/health", headers={"X-Vortex-Token": self.token})[0], 429)
        with self.store.connect() as db:
            rows = [dict(r) for r in db.execute("SELECT event_type, payload_json FROM audit_events ORDER BY sequence")]
        audit_text = json.dumps(rows)
        self.assertIn("auth_rate_limited", audit_text)
        self.assertNotIn(secret_guess, audit_text)
        self.assertTrue(self.store.verify_audit()["valid"])

    def test_per_server_session_isolation(self):
        server2 = BoundedThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        token2 = vtx_backend.generate_sidecar_token()
        server2.token = token2
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        try:
            base2 = f"http://127.0.0.1:{server2.server_port}"
            st1, hdrs1, _ = self._raw(
                "POST", "/api/auth/session", body=b"{}",
                headers={"Content-Type": "application/json", "X-Vortex-Token": self.token},
            )
            self.assertEqual(st1, 200)
            cookie1 = hdrs1["Set-Cookie"].split(";", 1)[0]
            # Session from server1 must NOT authenticate server2 even if tokens matched.
            server2.token = self.token
            self.assertEqual(self._raw("GET", "/api/auth/status", headers={"Cookie": cookie1}, base=base2)[0], 401)
            self.assertEqual(self._raw("GET", "/api/auth/status", headers={"Cookie": cookie1})[0], 200)
        finally:
            server2.shutdown()
            server2.server_close()
            thread2.join(timeout=2)

    def test_sidecar_url_ignores_spoofed_host_and_foreign_body(self):
        dummy = object.__new__(VortexHandler)
        dummy.server = self.server
        dummy.connection = None
        dummy.headers = {"Host": "evil.example:9999"}
        expected_url = f"http://127.0.0.1:{self.server.server_port}/"
        self.assertEqual(dummy._sidecar_url_from_request({}), expected_url)
        with self.assertRaises(ValueError):
            dummy._sidecar_url_from_request({"sidecar_url": "http://evil.example:9999/"})
        with self.assertRaises(ValueError):
            dummy._sidecar_url_from_request({"sidecar_url": "http://user:pass@127.0.0.1:8765/"})

    def test_serve_cli_token_stdin_auto_token_and_cleanup(self):
        rt = self.root / "sub-rt"
        data = self.root / "sub-data"
        cfg = self.root / "sub-cfg"
        for d in (rt, data, cfg):
            d.mkdir(mode=0o700, exist_ok=True)
        env = {
            **os.environ,
            "VORTEX_RUNTIME_DIR": str(rt),
            "VORTEX_DATA_DIR": str(data),
            "VORTEX_CONFIG_DIR": str(cfg),
        }
        env.pop("VORTEX_SIDECAR_TOKEN", None)

        # 1) --token-stdin keeps capability out of /proc/<pid>/environ.
        stdin_token = vtx_backend.generate_sidecar_token()
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "backend" / "vortex_backend.py"), "--host", "127.0.0.1", "--port", "0", "--token-stdin"],
            cwd=str(ROOT), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(stdin_token + "\n")
            proc.stdin.close()
            boot = json.loads(proc.stdout.readline())
            self.assertEqual(boot["backend"], "online")
            self.assertTrue(boot["auth_required"])
            self.assertNotIn("token", boot)
            self.assertNotIn(stdin_token, json.dumps(boot))
            # Confirm sidecar.json omits raw token and sidecar.token holds it (0600).
            self.assertNotIn(stdin_token, (rt / "sidecar.json").read_text(encoding="utf-8"))
            self.assertEqual((rt / "sidecar.token").read_text(encoding="utf-8").strip(), stdin_token)
            self.assertEqual(stat.S_IMODE((rt / "sidecar.token").stat().st_mode), 0o600)
            # Confirm token is NOT in /proc/<pid>/environ.
            environ_blob = Path(f"/proc/{proc.pid}/environ").read_bytes()
            self.assertNotIn(stdin_token.encode("utf-8"), environ_blob)
            # Unauthenticated request gets 401; capability request gets 200.
            port = boot["port"]
            self.assertEqual(self._raw("GET", "/api/auth/status", base=f"http://127.0.0.1:{port}")[0], 401)
            self.assertEqual(
                self._raw("GET", "/api/auth/status", base=f"http://127.0.0.1:{port}", headers={"X-Vortex-Token": stdin_token})[0],
                200,
            )
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        self.assertFalse((rt / "sidecar.json").exists())
        self.assertFalse((rt / "sidecar.token").exists())

        # 2) Auto-generated token when neither --token nor --token-stdin is passed.
        proc2 = subprocess.Popen(
            [sys.executable, str(ROOT / "backend" / "vortex_backend.py"), "--host", "127.0.0.1", "--port", "0"],
            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            assert proc2.stdout is not None
            boot2 = json.loads(proc2.stdout.readline())
            auto_token = (rt / "sidecar.token").read_text(encoding="utf-8").strip()
            self.assertGreaterEqual(len(auto_token), 32)
            self.assertNotIn(auto_token, json.dumps(boot2))
            port2 = boot2["port"]
            self.assertEqual(self._raw("GET", "/api/auth/status", base=f"http://127.0.0.1:{port2}")[0], 401)
            self.assertEqual(
                self._raw("GET", "/api/auth/status", base=f"http://127.0.0.1:{port2}", headers={"X-Vortex-Token": auto_token})[0],
                200,
            )
        finally:
            proc2.terminate()
            proc2.wait(timeout=10)
            for stream in (proc2.stdout, proc2.stderr):
                if stream is not None:
                    stream.close()

    def test_tls_sidecar_sets_secure_cookie_and_https_url(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl is unavailable")
        cert = self.root / "cert.pem"
        key = self.root / "key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key), "-out", str(cert), "-days", "1",
                "-subj", "/CN=127.0.0.1",
            ],
            check=True, capture_output=True, timeout=30,
        )
        os.chmod(key, 0o600)
        tls_server = vtx_backend.sidecar_server("127.0.0.1", 0, self.handler, tls_cert=str(cert), tls_key=str(key))
        tls_token = vtx_backend.generate_sidecar_token()
        tls_server.token = tls_token
        thread = threading.Thread(target=tls_server.serve_forever, daemon=True)
        thread.start()
        try:
            ctx = ssl.create_default_context(cafile=str(cert))
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            url = f"https://127.0.0.1:{tls_server.server_port}/api/auth/session"
            req = urllib.request.Request(
                url, data=b"{}", method="POST",
                headers={"Content-Type": "application/json", "X-Vortex-Token": tls_token},
            )
            with urllib.request.urlopen(req, context=ctx, timeout=8) as resp:
                self.assertEqual(resp.status, 200)
                set_cookie = resp.headers.get("Set-Cookie", "")
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Strict", set_cookie)
                self.assertIn("Secure", set_cookie)
            dummy = object.__new__(VortexHandler)
            dummy.server = tls_server
            dummy.connection = None
            dummy.headers = {"Host": "evil.example"}
            self.assertEqual(dummy._sidecar_url_from_request({}), f"https://127.0.0.1:{tls_server.server_port}/")
        finally:
            tls_server.shutdown()
            tls_server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
