"""Phase 8 security tests: Electron helper invariants (via Node), provider outbound URL/redirect blocking, config clamping, and webapi JSON strictness."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from backend import config as cfg
from backend import webapi
from backend.providers import manager as pmanager


class Phase8DesktopWebTests(unittest.TestCase):
    def test_desktop_security_and_window_control_guards(self):
        script = r"""
const assert = require('assert');
const sec = require('./desktop/security');
const wc = require('./desktop/window-controls');

// Double-encoded traversal & backslash rejected
assert.strictEqual(sec.isAllowedApiRequest('/api/reports/%252e%252e/secrets', 'GET'), false);
assert.strictEqual(sec.isAllowedApiRequest('/api/reports/..%2fsecrets', 'GET'), false);
assert.strictEqual(sec.isAllowedApiRequest('/api/reports/ok', 'GET'), true);
assert.strictEqual(sec.isSidecarDownloadUrl('http://127.0.0.1:8080/api/reports/%252e%252e/download', 'http://127.0.0.1:8080'), false);
assert.strictEqual(sec.isSidecarDownloadUrl('http://127.0.0.1:8080/api/reports/r1/download', 'http://127.0.0.1:8080'), true);

// External URL userinfo rejected
assert.strictEqual(sec.isExternalWebUrl('https://user:pass@example.com/path'), false);
assert.strictEqual(sec.isExternalWebUrl('http://example.com/path'), false);
assert.strictEqual(sec.isExternalWebUrl('https://example.com/docs'), true);

// Renderer request allowlist (blocks external hosts, permits sidecar HTTP/WS, data:, blob:)
const sidecar = 'http://127.0.0.1:9999';
assert.strictEqual(sec.isAllowedRendererRequest('http://127.0.0.1:9999/api/health', sidecar), true);
assert.strictEqual(sec.isAllowedRendererRequest('ws://127.0.0.1:9999/api/remote-desktop/sessions/s1/stream', sidecar), true);
assert.strictEqual(sec.isAllowedRendererRequest('data:image/png;base64,AAAA', sidecar), true);
assert.strictEqual(sec.isAllowedRendererRequest('data:text/html,<script>alert(1)</script>', sidecar), false);
assert.strictEqual(sec.isAllowedRendererRequest('blob:http://127.0.0.1:9999/abc', sidecar), true);
assert.strictEqual(sec.isAllowedRendererRequest('blob:https://evil.example/abc', sidecar), false);
assert.strictEqual(sec.isAllowedRendererRequest('https://evil.example/steal', sidecar), false);
assert.strictEqual(sec.isAllowedRendererRequest('http://169.254.169.254/latest/meta-data', sidecar), false);

// Window control IPC rejects untrusted senders and subframes
const handlers = {};
const listeners = {};
const ipcMain = {
  on: (ch, fn) => { listeners[ch] = fn; },
  handle: (ch, fn) => { handlers[ch] = fn; },
};
let minimized = 0;
const fakeWin = {
  isDestroyed: () => false, isMinimizable: () => true, isMaximizable: () => true,
  isClosable: () => true, isMinimized: () => false, isMaximized: () => false,
  isFullScreen: () => false, minimize: () => { minimized++; },
  webContents: { isDestroyed: () => false, send: () => {} },
};
const BrowserWindow = { fromWebContents: () => fakeWin };
const mainFrame = { url: sidecar + '/' };
const subFrame = { url: sidecar + '/frame' };
wc.registerWindowControls(ipcMain, BrowserWindow, ev => ev.senderFrame === mainFrame);
listeners[wc.CONTROL_CHANNEL]({ sender: { mainFrame }, senderFrame: subFrame }, 'minimize');
assert.strictEqual(minimized, 0);
assert.throws(() => handlers[wc.STATE_CHANNEL]({ sender: { mainFrame }, senderFrame: subFrame }), /untrusted/);
listeners[wc.CONTROL_CHANNEL]({ sender: { mainFrame }, senderFrame: mainFrame }, 'minimize');
assert.strictEqual(minimized, 1);
console.log('OK');
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("OK", proc.stdout)

    def test_provider_http_json_rejects_non_https_userinfo_and_redirects(self):
        for bad in (
            "http://api.openai.com/v1/models",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
            "https://user:pass@api.example.com/v1/models",
            "http://user:pass@127.0.0.1:11434/api/tags",
        ):
            with self.assertRaises(pmanager.ProviderError, msg=bad):
                pmanager._validate_outbound_url(bad)
        # Valid HTTPS & loopback HTTP allowed
        pmanager._validate_outbound_url("https://api.openai.com/v1/models")
        pmanager._validate_outbound_url("http://127.0.0.1:11434/api/tags")
        pmanager._validate_outbound_url("http://localhost:11434/api/tags")
        # Redirect handler refuses redirects
        handler = pmanager._NoRedirectHandler()
        with self.assertRaises(pmanager.ProviderError):
            handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/")

    def test_config_clamps_remote_desktop_and_llamafile_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            prev_cfg = os.environ.get("VORTEX_CONFIG_DIR")
            prev_off = os.environ.get("VORTEX_OFFLINE")
            os.environ["VORTEX_CONFIG_DIR"] = tmp
            os.environ["VORTEX_OFFLINE"] = " TRUE "
            try:
                saved = cfg.save_settings({
                    "remote_desktop_idle_seconds": 1,
                    "remote_desktop_max_sessions": 9999,
                    "llamafile_endpoint": "https://evil.example:8080",
                })
                self.assertEqual(saved["remote_desktop_idle_seconds"], 60)
                self.assertEqual(saved["remote_desktop_max_sessions"], 16)
                self.assertEqual(saved["llamafile_endpoint"], "")
                self.assertTrue(saved["offline"])
                loaded = cfg.load_settings()
                self.assertEqual(loaded["llamafile_endpoint"], "")
                self.assertEqual(loaded["remote_desktop_idle_seconds"], 60)
                # Loopback llamafile endpoint accepted
                saved2 = cfg.save_settings({"llamafile_endpoint": "http://127.0.0.1:8080"})
                self.assertTrue(saved2["llamafile_endpoint"].startswith("http://127.0.0.1:8080"))
            finally:
                if prev_cfg is None:
                    os.environ.pop("VORTEX_CONFIG_DIR", None)
                else:
                    os.environ["VORTEX_CONFIG_DIR"] = prev_cfg
                if prev_off is None:
                    os.environ.pop("VORTEX_OFFLINE", None)
                else:
                    os.environ["VORTEX_OFFLINE"] = prev_off

    def test_webapi_rejects_non_object_json_and_bounds_rate_key(self):
        for payload in (b"[]", b'"hello"', b"123", b"true"):
            code, body = webapi.handle_request("POST", "/api/workspace/turn", payload, client_ip="1.2.3.4")
            self.assertEqual(code, 400)
            self.assertEqual(body["error"]["code"], "bad_request")
        huge_ip = "a" * 50000
        webapi._rate_limited(huge_ip, "default")
        self.assertTrue(all(len(k) < 200 for k in webapi._RATE_BUCKETS))


if __name__ == "__main__":
    unittest.main()
