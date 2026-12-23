"""Phase 5 security tests: secret storage, unified redaction, audit integrity, DB WAL perms, and web security headers."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from backend import secretstore
from backend.providers import keys
from backend.vortex_backend import Store, redact


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class _FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _FakeHandlerBase:
    def __init__(self, method: str, path: str, headers: dict, body: bytes = b""):
        self.command = method
        self.path = path
        self.headers = _FakeHeaders(headers)
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.client_address = ("127.0.0.1", 54321)
        self.status_code = None
        self.sent_headers: dict[str, str] = {}

    def send_response(self, code):
        self.status_code = code

    def send_header(self, k, v):
        self.sent_headers[k.lower()] = v

    def end_headers(self):
        return


class Phase5SecretsAndAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["VORTEX_DATA_DIR"] = str(Path(self.tmp.name) / "data")
        cfg = Path(self.tmp.name) / "cfg"
        cfg.mkdir(parents=True, exist_ok=True)
        self._prev_cfg = os.environ.get("VORTEX_CONFIG_DIR")
        os.environ["VORTEX_CONFIG_DIR"] = str(cfg)
        self._prev_tok = os.environ.get("VORTEX_SIDECAR_TOKEN")
        keys.invalidate_cache()
        self.store = Store(Path(self.tmp.name) / "data" / "vortex.db")

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("VORTEX_DATA_DIR", None)
        if self._prev_cfg is None:
            os.environ.pop("VORTEX_CONFIG_DIR", None)
        else:
            os.environ["VORTEX_CONFIG_DIR"] = self._prev_cfg
        if self._prev_tok is None:
            os.environ.pop("VORTEX_SIDECAR_TOKEN", None)
        else:
            os.environ["VORTEX_SIDECAR_TOKEN"] = self._prev_tok
        keys.invalidate_cache()

    def test_secretstore_validation_permissions_and_redaction(self):
        for bad in ("abc\ndef", "abc\rdef", "abc\x00def", "x" * 4097):
            with self.assertRaises(ValueError):
                secretstore.put("openai_api_key", bad)

        secret_val = "vtx-local-test-secret+value/987654"
        st = secretstore.put("openai_api_key", secret_val)
        self.assertIsNone(st["values"])
        self.assertIn("openai_api_key", st["configured"])

        sec_path = Path(os.environ["VORTEX_CONFIG_DIR"]) / "secrets.json"
        self.assertEqual(stat.S_IMODE(sec_path.stat().st_mode), 0o600)

        # Raw and URL-encoded forms are both redacted via redact() and redact_secrets().
        encoded = urllib.parse.quote(secret_val, safe="")
        self.assertNotIn(secret_val, redact(f"leaked={secret_val}"))
        self.assertNotIn(encoded, redact(f"https://example.test/?q={encoded}"))
        self.assertNotIn(secret_val, keys.redact_secrets(f"raw {secret_val}"))

    def test_unified_redaction_covers_headers_cookies_jwts_prefixes_and_pem(self):
        sidecar_tok = "supersecret-sidecar-capability-token-123456"
        os.environ["VORTEX_SIDECAR_TOKEN"] = sidecar_tok
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart12345"
        pem = "-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIIF...\n-----END ENCRYPTED PRIVATE KEY-----"
        samples = [
            sidecar_tok,
            "Basic dXNlcjpzZWNyZXQ=",
            "Token abcd1234efgh5678",
            "Bearer my-bearer-token-999999",
            "X-Vortex-Token: deadbeef1234567890",
            "X-API-Key: superkeyvalue12345",
            "Cookie: vortex_session=abcdef1234567890",
            "Set-Cookie: vortex_session=abcdef1234567890; HttpOnly",
            jwt,
            "sk-ant-api03-1234567890abcdefghijklmnop",
            "ghp_1234567890abcdefghijklmnop",
            "AKIAIOSFODNN7EXAMPLE",
            pem,
        ]
        for s in samples:
            out = redact(f"prefix {s} suffix")
            self.assertNotIn(s, out, f"unredacted sample: {s}")
            self.assertIn("REDACTED", out, s)
        self.assertEqual(redact("normal status line ok 200"), "normal status line ok 200")

    def test_audit_log_redacts_payloads_and_detects_tampering(self):
        secret = "sk-ant-api03-9999999999abcdefghijklmnop"
        self.store.append_audit("test_event", {"nested": [{"msg": f"Bearer {secret}"}], "note": "ok"})
        with self.store.connect() as db:
            row = db.execute("SELECT sequence, payload_json FROM audit_events ORDER BY sequence DESC LIMIT 1").fetchone()
        self.assertNotIn(secret, row["payload_json"])
        self.assertIn("REDACTED", row["payload_json"])
        self.assertTrue(self.store.verify_audit()["valid"])

        # Corrupt hash format -> caught by verify_audit()
        with self.store.connect() as db:
            db.execute("UPDATE audit_events SET event_hash='not-a-hash' WHERE sequence=?", (row["sequence"],))
        res = self.store.verify_audit()
        self.assertFalse(res["valid"])

    def test_db_directory_and_wal_shm_permissions_are_owner_only(self):
        db_dir = self.store.db_path.parent
        db_dir.chmod(0o755)
        self.store.db_path.chmod(0o644)
        for suffix in ("-wal", "-shm"):
            p = Path(str(self.store.db_path) + suffix)
            if p.exists():
                p.chmod(0o644)
        self.store.append_audit("perm_check", {"ok": True})
        self.assertEqual(stat.S_IMODE(db_dir.stat().st_mode), 0o700)
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.store.db_path) + suffix)
            if p.exists():
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)

    def test_web_api_and_preview_emit_security_headers_and_enforce_64k_cap(self):
        root = Path(__file__).resolve().parents[1]
        api_mod = _load_module("test_api_index_mod", root / "api" / "index.py")
        preview_mod = _load_module("test_web_preview_mod", root / "scripts" / "web_preview.py")

        class _ApiH(_FakeHandlerBase):
            _client_ip = api_mod.handler._client_ip
            _dispatch = api_mod.handler._dispatch

        h_ok = _ApiH("GET", "/api/health", {})
        h_ok._dispatch("GET")
        self.assertEqual(h_ok.status_code, 200)
        for hdr in ("x-content-type-options", "x-frame-options", "referrer-policy", "permissions-policy", "cross-origin-opener-policy", "cross-origin-resource-policy", "cache-control"):
            self.assertIn(hdr, h_ok.sent_headers, hdr)
        self.assertEqual(h_ok.sent_headers["x-content-type-options"], "nosniff")
        self.assertEqual(h_ok.sent_headers["x-frame-options"], "DENY")

        h_big = _ApiH("POST", "/api/turn", {"Content-Length": str(70 * 1024)}, b"{}")
        h_big._dispatch("POST")
        self.assertEqual(h_big.status_code, 413)

        class _PrevH(_FakeHandlerBase):
            _api = preview_mod.Handler._api

        p_big = _PrevH("POST", "/api/turn?foo=bar", {"Content-Length": str(70 * 1024)}, b"{}")
        p_big._api("POST")
        self.assertEqual(p_big.status_code, 413)
        self.assertEqual(p_big.sent_headers["x-frame-options"], "DENY")


if __name__ == "__main__":
    unittest.main()
