import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from backend import vortex_backend as vtx_backend
from backend.vortex_backend import ExecutionManager, SessionManager, Store, VortexHandler
from backend.workspace import Workspace


class HttpApiTests(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors: server worker threads may still flush audit/db
        # files for a few ms after shutdown(); the OS removes the dir either way.
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["VORTEX_DATA_DIR"] = self.tmp.name
        # Root runs deliberately use the root config home, so isolate the
        # sidecar's explicit configuration override rather than relying on
        # XDG_CONFIG_HOME. This keeps operator toggles out of HTTP tests.
        self._previous_config_dir = os.environ.get("VORTEX_CONFIG_DIR")
        config_dir = Path(self.tmp.name) / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        os.environ["VORTEX_CONFIG_DIR"] = str(config_dir)
        self.store = Store(Path(self.tmp.name) / "vortex.db")
        handler = VortexHandler
        handler.store = self.store
        handler.executor = ExecutionManager(self.store)
        handler.sessions = SessionManager(self.store, idle_seconds=120)
        handler.workspace = Workspace(self.store)
        handler.executor.workspace = handler.workspace
        handler.frontend = Path(__file__).resolve().parent.parent / "frontend"
        handler.token = None
        handler.allow_remote_host = False
        with handler.browser_sessions_lock:
            handler.browser_sessions.clear()
        self.handler = handler
        self.test_token = "a" * 64
        self.server = vtx_backend.BoundedThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.token = self.test_token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def test_dependency_python_fallback_preserves_executable_trust(self):
        safe = {"state": "installed", "realpath": "/usr/bin/python3"}
        with patch.object(vtx_backend.sys, "executable", "/unsafe/python"), patch.object(vtx_backend, "probe_executable", side_effect=[{"state": "unsafe"}, safe]) as probe:
            self.assertEqual(vtx_backend.trusted_python_runtime(), safe)
            self.assertEqual([call.args[0] for call in probe.call_args_list], ["/unsafe/python", "/usr/bin/python3"])
        with patch.object(vtx_backend, "probe_executable", return_value={"state": "unsafe", "realpath": "/unsafe/python"}):
            with self.assertRaisesRegex(PermissionError, "trusted Python"):
                vtx_backend.trusted_python_runtime()

    def test_react_csp_authorizes_only_exact_inline_bundle(self):
        import base64
        import hashlib
        import re
        status, headers, body = self._raw("GET", "/")
        self.assertEqual(status, 200)
        scripts = re.findall(rb"<script\b[^>]*>(.*?)</script\s*>", body, re.I | re.S)
        policy = headers["Content-Security-Policy"]
        script_policy = next(part for part in policy.split(";") if "script-src" in part)
        self.assertNotIn("unsafe-inline", script_policy)
        for script in scripts:
            if script.strip():
                digest = base64.b64encode(hashlib.sha256(script).digest()).decode()
                self.assertIn("'sha256-" + digest + "'", script_policy)
        _, head, empty = self._raw("HEAD", "/")
        self.assertEqual(empty, b"")
        self.assertEqual(head["Content-Security-Policy"], policy)
        _, api_headers, _ = self._raw("GET", "/api/sessions")
        self.assertNotIn("sha256-", api_headers["Content-Security-Policy"])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.handler.executor.shutdown()
        self.handler.sessions.shutdown()
        self.handler.token = None
        with self.handler.browser_sessions_lock:
            self.handler.browser_sessions.clear()
        self.tmp.cleanup()
        os.environ.pop("VORTEX_DATA_DIR", None)
        if self._previous_config_dir is None:
            os.environ.pop("VORTEX_CONFIG_DIR", None)
        else:
            os.environ["VORTEX_CONFIG_DIR"] = self._previous_config_dir

    def _json(self, method, path, body=None, expected=200, timeout=8):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if self.server.token:
            headers["X-Vortex-Token"] = self.server.token
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read())
                self.assertEqual(response.status, expected)
                return payload
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read())
                if exc.code != expected:
                    raise AssertionError(f"{method} {path} expected {expected} got {exc.code}: {payload}") from exc
                return payload
            finally:
                exc.close()

    def _raw(self, method, path, *, body=None, headers=None):
        request = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.headers, exc.read()
            finally:
                exc.close()

    def _exchange_browser_session(self, token="t" * 64):
        self.server.token = token
        status, headers, body = self._raw(
            "POST", "/api/auth/session", body=b"{}",
            headers={"Content-Type": "application/json", "X-Vortex-Token": token},
        )
        self.assertEqual(status, 200, body)
        cookie_header = headers.get("Set-Cookie") or ""
        cookie = cookie_header.split(";", 1)[0]
        self.assertTrue(cookie.startswith("Vortex-Session="), cookie_header)
        return cookie, headers, json.loads(body)

    def test_http_rejects_dns_rebinding_and_cross_origin_browser_requests(self):
        status, headers, _body = self._raw("GET", "/api/sessions", headers={"Host": "attacker.example", "Origin": "http://attacker.example"})
        self.assertEqual(status, 421)
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))

        status, headers, _body = self._raw("GET", "/api/sessions", headers={"Origin": "null"})
        self.assertEqual(status, 403)
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))

        status, _headers, _body = self._raw("GET", "/api/sessions", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

    def test_http_requires_json_media_type_for_mutations(self):
        status, _headers, body = self._raw("POST", "/api/settings", body=b'{"offline":true}', headers={"Content-Type": "text/plain", "X-Vortex-Token": self.test_token})
        self.assertEqual(status, 415)
        self.assertEqual(json.loads(body)["error"]["code"], "unsupported_media_type")

        status, headers, _body = self._raw("POST", "/api/settings", body=b"{}", headers={"Content-Type": "application/json", "Origin": self.base, "X-Vortex-Token": self.test_token})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), self.base)

    def test_authenticated_null_origin_is_narrowly_allowed(self):
        token = "t" * 64
        self.server.token = token
        try:
            status, headers, _body = self._raw("GET", "/api/sessions", headers={"Origin": "null", "X-Vortex-Token": token})
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "null")
            status, headers, _body = self._raw("GET", "/api/sessions", headers={"Origin": "null"})
            self.assertEqual(status, 403)
            self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
        finally:
            self.server.token = self.test_token

    def test_capability_protects_api_but_leaves_bootstrap_assets_public(self):
        self.server.token = "b" * 64
        for method, route in (("GET", "/"), ("GET", "/index.html"), ("GET", "/assets/app.js"), ("HEAD", "/assets/styles.css")):
            status, _headers, body = self._raw(method, route)
            self.assertEqual(status, 200, f"{method} {route}: {body[:200]!r}")
        for method, route in (("GET", "/api/health"), ("HEAD", "/api/health"), ("GET", "/api/reports/system?format=json")):
            status, _headers, body = self._raw(method, route)
            self.assertEqual(status, 401, f"{method} {route}: {body[:200]!r}")
            if method != "HEAD":
                self.assertEqual(json.loads(body)["error"]["code"], "unauthorized")

    def test_browser_capability_exchange_issues_http_only_fixed_session(self):
        token = "c" * 64
        self.server.token = None
        wrong_status, wrong_headers, wrong_body = self._raw(
            "POST", "/api/auth/session", body=b"{}",
            headers={"Content-Type": "application/json", "X-Vortex-Token": "x" * 64},
        )
        # Missing/unconfigured token must still fail closed.
        self.assertEqual(wrong_status, 401)
        self.assertIsNone(wrong_headers.get("Set-Cookie"))
        self.assertEqual(json.loads(wrong_body)["error"]["code"], "unauthorized")

        cookie, headers, payload = self._exchange_browser_session(token)
        set_cookie = headers.get("Set-Cookie") or ""
        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["expires_in"], 28800)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertIn("Max-Age=28800", set_cookie)
        self.assertNotIn(token, set_cookie + json.dumps(payload))
        wrong_status, wrong_headers, _wrong_body = self._raw(
            "POST", "/api/auth/session", body=b"{}",
            headers={"Content-Type": "application/json", "X-Vortex-Token": "x" * 64},
        )
        self.assertEqual(wrong_status, 401)
        self.assertIsNone(wrong_headers.get("Set-Cookie"))

        status, _headers, body = self._raw("GET", "/api/health", headers={"Cookie": cookie})
        self.assertEqual(status, 200, body)
        # A browser session cannot renew or mint another browser session. The
        # fixed eight-hour lifetime can only be replaced with the capability.
        status, headers, body = self._raw(
            "POST", "/api/auth/session", body=b"{}",
            headers={"Content-Type": "application/json", "Cookie": cookie},
        )
        self.assertEqual(status, 401, body)
        self.assertIsNone(headers.get("Set-Cookie"))

    def test_browser_session_expiry_rotation_and_malformed_cookies_fail_closed(self):
        token = "d" * 64
        cookie, _headers, _payload = self._exchange_browser_session(token)
        session_id = cookie.split("=", 1)[1]
        with self.server.browser_sessions_lock:
            expiry, fingerprint = self.server.browser_sessions[session_id]
            self.assertGreater(expiry, time.monotonic())
            self.server.browser_sessions[session_id] = (time.monotonic() - 1, fingerprint)
        status, _headers, _body = self._raw("GET", "/api/health", headers={"Cookie": cookie})
        self.assertEqual(status, 401)
        with self.server.browser_sessions_lock:
            self.assertNotIn(session_id, self.server.browser_sessions)

        cookie, _headers, _payload = self._exchange_browser_session(token)
        session_id = cookie.split("=", 1)[1]
        self.server.token = "e" * 64
        status, _headers, _body = self._raw("GET", "/api/health", headers={"Cookie": cookie})
        self.assertEqual(status, 401, "sessions must be bound to the capability that issued them")
        with self.server.browser_sessions_lock:
            self.assertNotIn(session_id, self.server.browser_sessions)

        malformed = (
            "Vortex-Session=",
            "Vortex-Session=" + "a" * 63,
            "Vortex-Session=" + "g" * 64,
            "Vortex-Session=not-a-session; other=value",
            'Vortex-Session="unterminated',
            "other=value; Vortex-Session",
        )
        for raw_cookie in malformed:
            status, _headers, body = self._raw("GET", "/api/health", headers={"Cookie": raw_cookie})
            self.assertEqual(status, 401, (raw_cookie, body[:200]))

    def test_browser_session_retention_is_bounded_and_evicts_oldest(self):
        token = "f" * 64
        issued = []
        for _ in range(vtx_backend.BROWSER_SESSION_LIMIT + 8):
            cookie, _headers, _payload = self._exchange_browser_session(token)
            issued.append(cookie)
        with self.server.browser_sessions_lock:
            self.assertEqual(len(self.server.browser_sessions), vtx_backend.BROWSER_SESSION_LIMIT)
            retained = set(self.server.browser_sessions)
        self.assertNotIn(issued[0].split("=", 1)[1], retained)
        self.assertIn(issued[-1].split("=", 1)[1], retained)
        old_status, _headers, _body = self._raw("GET", "/api/health", headers={"Cookie": issued[0]})
        new_status, _headers, body = self._raw("GET", "/api/health", headers={"Cookie": issued[-1]})
        self.assertEqual(old_status, 401)
        self.assertEqual(new_status, 200, body)

    def test_browser_sessions_are_thread_safe_and_duplicate_cookies_fail_closed(self):
        token = "7" * 64
        self.server.token = token

        def exchange(_index):
            return self._raw(
                "POST", "/api/auth/session", body=b"{}",
                headers={"Content-Type": "application/json", "X-Vortex-Token": token},
            )

        with ThreadPoolExecutor(max_workers=16) as pool:
            issued = list(pool.map(exchange, range(96)))
        self.assertTrue(all(status == 200 for status, _headers, _body in issued))
        cookie_values = [headers.get("Set-Cookie", "").split(";", 1)[0].split("=", 1)[1] for _status, headers, _body in issued]
        self.assertEqual(len(cookie_values), len(set(cookie_values)))
        with self.server.browser_sessions_lock:
            retained = tuple(self.server.browser_sessions)
        self.assertEqual(len(retained), vtx_backend.BROWSER_SESSION_LIMIT)

        def authorized(session_id):
            return self._raw("GET", "/api/health", headers={"Cookie": f"Vortex-Session={session_id}"})[0]

        with ThreadPoolExecutor(max_workers=16) as pool:
            statuses = list(pool.map(authorized, retained * 4))
        self.assertTrue(all(status == 200 for status in statuses))
        duplicate = f"Vortex-Session={retained[0]}; Vortex-Session={'0' * 64}"
        status, _headers, _body = self._raw("GET", "/api/health", headers={"Cookie": duplicate})
        self.assertEqual(status, 401)

    def test_browser_session_authorizes_downloads_and_reconnect_streams(self):
        cookie, _headers, _payload = self._exchange_browser_session("r" * 64)
        denied, _headers, _body = self._raw("GET", "/api/reports/system?format=json")
        self.assertEqual(denied, 401)
        status, headers, body = self._raw("GET", "/api/reports/system?format=json", headers={"Cookie": cookie})
        self.assertEqual(status, 200, body[:200])
        self.assertIn("attachment", headers.get("Content-Disposition", ""))

        session_id = "remote-reconnect"
        at = vtx_backend.now_iso()
        self.store.save_session({
            "id": session_id, "name": "reconnect", "shell": "/bin/sh", "cwd": self.tmp.name,
            "command": ["/bin/sh"], "pid": None, "cols": 80, "rows": 24,
            "status": "exited", "started_at": at, "ended_at": at, "last_activity": at,
            "exit_code": 0, "signal": None, "termination_reason": "exit",
        })
        self.store.save_session_event(session_id, {"seq": 1, "at": at, "stream": "pty", "data": "remote"})
        status, headers, body = self._raw("GET", f"/api/sessions/{session_id}/stream?since=0", headers={"Cookie": cookie})
        self.assertEqual(status, 200, body)
        self.assertEqual(headers.get_content_type(), "text/event-stream")
        self.assertIn(b'"data": "remote"', body)

    def test_aiops_stream_emits_live_routing_snapshot(self):
        def workers():
            return [item for item in threading.enumerate() if "process_request_thread" in item.name]

        request = urllib.request.Request(self.base + "/api/aiops/stream", headers={"X-Vortex-Token": self.test_token})
        with urllib.request.urlopen(request, timeout=30) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "text/event-stream")
            raw = b""
            while b"\n\n" not in raw:
                chunk = response.read(1)
                if not chunk:
                    break
                raw += chunk
                self.assertLess(len(raw), 128 * 1024, "first stream event must arrive promptly")
            # The stream must stay open between events while the client listens.
            time.sleep(0.5)
            self.assertEqual(1, len(workers()))
        text = raw.decode("utf-8")
        self.assertIn("event: routing", text)
        payload = None
        for line in text.splitlines():
            if line.startswith("data: "):
                payload = json.loads(line[6:])
                break
        self.assertIsNotNone(payload)
        self.assertIn("winner", payload["routing"])
        self.assertIn("ranking", payload["routing"])
        self.assertIn("models", payload)
        # A closed stream must release its server thread, not sleep through the
        # interval and then work on state that belongs to somebody else.
        deadline = time.monotonic() + 5
        while workers() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([], workers())

    def test_http_security_headers_and_query_safe_logging(self):
        import contextlib
        import io
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            status, headers, _body = self._raw("GET", "/api/dependencies/proposal?id=query-secret-value", headers={"X-Vortex-Token": self.test_token})
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")
        self.assertNotIn("query-secret-value", captured.getvalue())
        self.assertIn("/api/dependencies/proposal", captured.getvalue())

    def test_frame_allowlist_frames_only_listed_preview_hosts(self):
        original_hosts = self.handler.frame_hosts
        original_remote = self.handler.allow_remote_host
        try:
            self.handler.frame_hosts = ["preview.example", ".e2b.app"]
            self.handler.allow_remote_host = True  # non-loopback bind, like a preview proxy
            status, headers, _ = self._raw("GET", "/api/health", headers={"Host": "preview.example", "X-Vortex-Token": self.test_token})
            self.assertEqual(status, 200)
            self.assertIn("frame-ancestors 'self' https://preview.example", headers.get("Content-Security-Policy", ""))
            self.assertIsNone(headers.get("X-Frame-Options"), "framed origin relies on CSP frame-ancestors, not X-Frame-Options")
            status2, headers2, _ = self._raw("GET", "/api/health", headers={"Host": "4173-abc.e2b.app", "X-Vortex-Token": self.test_token})
            self.assertEqual(status2, 200)
            self.assertIn("frame-ancestors 'self' https://4173-abc.e2b.app", headers2.get("Content-Security-Policy", ""))
            status3, headers3, _ = self._raw("GET", "/api/health", headers={"Host": "evil.example", "X-Vortex-Token": self.test_token})
            self.assertEqual(status3, 200)
            self.assertIn("frame-ancestors 'none'", headers3.get("Content-Security-Policy", ""))
            self.assertEqual(headers3.get("X-Frame-Options"), "DENY")
        finally:
            self.handler.frame_hosts = original_hosts
            self.handler.allow_remote_host = original_remote

    def test_workspace_turn_creates_task_and_conversation(self):
        payload = self._json("POST", "/api/workspace/turn", {"request": "whoami", "cwd": self.tmp.name})
        self.assertTrue(payload["conversation"]["id"])
        self.assertTrue(payload["task"]["id"].startswith("VTX-"))
        self.assertEqual(payload["plan"]["kind"], "identity")
        self.assertIn(payload["guardian"]["authority"], ("vortex-guardian",))

    def test_conversation_edit_branch_route(self):
        created = self._json("POST", "/api/conversations", {"title": "branch-source"}, expected=201)
        conv_id = created["conversation"]["id"]
        turn = self._json("POST", "/api/workspace/turn", {"request": "whoami", "cwd": self.tmp.name, "conversation_id": conv_id})
        self.assertEqual(turn["conversation"]["id"], conv_id)
        messages = self._json("GET", f"/api/conversations/{conv_id}")["messages"]
        user_msg = next(item for item in messages if item["role"] == "user")
        branch = self._json("POST", f"/api/conversations/{conv_id}/messages/{user_msg['id']}/edit", {"content": "whoami please"}, expected=201)
        self.assertEqual(branch["conversation"]["parent_id"], conv_id)
        self.assertEqual(branch["messages"][0]["content"], "whoami please")

    def test_reject_and_pause_routes(self):
        turn = self._json("POST", "/api/workspace/turn", {"request": "whoami", "cwd": self.tmp.name})
        plan_id = turn["plan"]["id"]
        task_id = turn["task"]["id"]
        rejected = self._json("POST", f"/api/plans/{plan_id}/reject", {"task_id": task_id})
        self.assertTrue(rejected["rejected"])
        self.assertEqual(rejected["task"]["state"], "CANCELLED")
        missing = self._json("POST", "/api/plans/does-not-exist/reject", {}, expected=404)
        self.assertEqual(missing["error"]["code"], "not_found")
        again = self._json("POST", "/api/workspace/turn", {"request": "system health", "cwd": self.tmp.name})
        paused = self._json("POST", f"/api/tasks/{again['task']['id']}/pause", {})
        self.assertEqual(paused["task"]["state"], "PAUSED")

    def test_assessment_only_includes_engagement_operations(self):
        created = self._json("POST", "/api/engagements", {
            "name": "lab",
            "authorization": "ticket-1",
            "targets": ["lab.example.test"],
            "excluded_targets": ["prod.example.test"],
            "owner": "operator",
            "environment": "authorized-lab",
        }, expected=201)
        eng_id = created["engagement"]["id"]
        self.assertEqual(created["engagement"]["excluded_targets"], ["prod.example.test"])
        report = self._json("GET", f"/api/reports/assessment/{eng_id}")
        self.assertEqual(report["report"]["operations"], 0)
        self.assertEqual(report["report"]["engagement"]["id"], eng_id)
        denied = self._json("GET", f"/api/reports/assessment/{eng_id}?format=exe", expected=422)
        self.assertEqual(denied["error"]["code"], "invalid_plan")

    def test_invalid_engagement_scope_does_not_leave_partial_authorization(self):
        before = len(self.store.list_engagements())
        denied = self._json("POST", "/api/engagements", {
            "name": "must-not-persist", "targets": ["lab.example.test"],
            "excluded_targets": [42],
        }, expected=422)
        self.assertIn("excluded_targets", denied["error"]["message"])
        self.assertEqual(len(self.store.list_engagements()), before)

    def test_missing_conversation_archive_and_delete_return_not_found(self):
        archived = self._json("POST", "/api/conversations/missing/archive", {}, expected=404)
        deleted = self._json("POST", "/api/conversations/missing/delete", {}, expected=404)
        self.assertEqual(archived["error"]["code"], "not_found")
        self.assertEqual(deleted["error"]["code"], "not_found")

    def test_feedback_is_persisted_not_only_reported_as_saved(self):
        payload = self._json("POST", "/api/feedback", {"rating": 4, "correction": "Use narrower evidence."}, expected=201)
        self.assertTrue(payload["saved"])
        feedback_id = payload["feedback"]["id"]
        with self.store.connect() as db:
            row = db.execute("SELECT rating,correction FROM feedback WHERE id=?", (feedback_id,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["rating"], 4)
        self.assertEqual(row["correction"], "Use narrower evidence.")

    def test_capabilities_and_close_engagement(self):
        caps = self._json("GET", "/api/capabilities")
        self.assertEqual(caps["product"], "Vortex Terminal")
        self.assertIn("typed-plan-execution", caps["implemented"])
        self.assertIn("nuclei-ffuf-nikto-amass-gobuster-adapters", caps["implemented"])
        self.assertIn("plugin-code-execution", caps["intentionally_not_implemented"])
        self.assertIn("sqlmap-msfconsole-execution", caps["unavailable_unless_installed"])
        created = self._json("POST", "/api/engagements", {
            "name": "lab-close", "authorization": "ticket-2", "targets": ["lab.example.test"],
        }, expected=201)
        closed = self._json("POST", f"/api/engagements/{created['engagement']['id']}/close", {})
        self.assertEqual(closed["engagement"]["status"], "closed")

    def test_refresh_health_and_agents_invalidate_deep_lookup_cache(self):
        vtx_backend.clear_probe_caches()
        with patch.object(vtx_backend, "_invalidate_probe_lookups", wraps=vtx_backend._invalidate_probe_lookups) as health_inv:
            self._json("GET", "/api/system/health?fresh=1")
        self.assertGreaterEqual(health_inv.call_count, 1, "health refresh must clear low-level probe caches")
        with patch.object(vtx_backend, "_invalidate_probe_lookups", wraps=vtx_backend._invalidate_probe_lookups) as agents_inv:
            self._json("GET", "/api/agents?fresh=1")
        self.assertGreaterEqual(agents_inv.call_count, 1, "agents refresh must clear low-level probe caches")
        vtx_backend.clear_probe_caches()

    def test_post_refresh_reports_all_subsystems_and_invalidates_scan_caches(self):
        gguf_mod = vtx_backend._load("models.gguf")
        router_mod = vtx_backend._load("models.router")
        with patch.object(vtx_backend, "clear_probe_caches", wraps=vtx_backend.clear_probe_caches) as clear_inv, \
             patch.object(gguf_mod, "invalidate_scan_cache", wraps=gguf_mod.invalidate_scan_cache) as gguf_inv, \
             patch.object(router_mod, "invalidate_status_cache", wraps=router_mod.invalidate_status_cache) as router_inv:
            payload = self._json("POST", "/api/refresh", {})
        self.assertEqual(payload["backend"], "online")
        summary = payload["refresh"]
        for section in ("agents", "tools", "host_tools", "gguf", "ollama", "dependencies"):
            self.assertIn(section, summary)
            self.assertNotEqual((summary[section] or {}).get("state"), "error", f"{section} probe errored: {summary[section]}")
        self.assertGreaterEqual(summary["elapsed_ms"], 0)
        for key in ("state", "files", "valid", "names", "engine"):
            self.assertIn(key, summary["gguf"])
        self.assertGreaterEqual(clear_inv.call_count, 1, "refresh must clear all aggregate probe caches")
        self.assertGreaterEqual(gguf_inv.call_count, 1, "refresh must force a fresh GGUF directory scan")
        self.assertGreaterEqual(router_inv.call_count, 1, "refresh must force a fresh routing status")
        vtx_backend.clear_probe_caches()

    def test_ollama_fresh_flag_invalidates_model_scan_caches_only_when_requested(self):
        gguf_mod = vtx_backend._load("models.gguf")
        router_mod = vtx_backend._load("models.router")
        with patch.object(gguf_mod, "invalidate_scan_cache", wraps=gguf_mod.invalidate_scan_cache) as gguf_inv, \
             patch.object(router_mod, "invalidate_status_cache", wraps=router_mod.invalidate_status_cache) as router_inv:
            cached = self._json("GET", "/api/ollama")
        self.assertIn("ollama", cached)
        self.assertIn("models", cached)
        self.assertIn("routing", cached)
        self.assertEqual(gguf_inv.call_count, 0, "cached model listing must not invalidate the scan")
        self.assertEqual(router_inv.call_count, 0, "cached model listing must not invalidate routing")
        with patch.object(gguf_mod, "invalidate_scan_cache", wraps=gguf_mod.invalidate_scan_cache) as gguf_inv2, \
             patch.object(router_mod, "invalidate_status_cache", wraps=router_mod.invalidate_status_cache) as router_inv2:
            fresh = self._json("GET", "/api/ollama?fresh=1")
        self.assertIn("routing", fresh)
        self.assertGreaterEqual(gguf_inv2.call_count, 1, "?fresh=1 must force a fresh GGUF directory scan")
        self.assertGreaterEqual(router_inv2.call_count, 1, "?fresh=1 must force a fresh routing status")
        vtx_backend.clear_probe_caches()

    def test_install_commands_endpoint_returns_live_missing_stack(self):
        payload = self._json("GET", "/api/install/commands")
        block = payload["install_commands"]
        self.assertIn("combined", block)
        self.assertIn("sections", block)
        self.assertIsInstance(block["nothing_missing"], bool)
        if not block["nothing_missing"]:
            self.assertIn("Vortex Terminal AI stack", block["combined"])
            self.assertGreaterEqual(len(block["sections"]), 1, "a host always has at least one missing AI layer to report honestly")
            for section in block["sections"]:
                self.assertTrue(section.get("id"))
                self.assertTrue(section.get("commands") or section.get("title"))

    def test_head_static_asset_returns_headers_without_body(self):
        request = urllib.request.Request(self.base + "/assets/app.js", method="HEAD")
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), b"")
            self.assertGreater(int(response.headers["Content-Length"] or 0), 0)
            self.assertTrue(response.headers.get("Content-Type", "").startswith("text/javascript"))

    def test_static_path_traversal_rejected(self):
        request = urllib.request.Request(self.base + "/assets/../backend/vortex_backend.py")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                status = response.status
                body = response.read()
        except urllib.error.HTTPError as exc:
            try:
                status = exc.code
                body = exc.read()
            finally:
                exc.close()
        self.assertIn(status, (404, 400))
        self.assertNotIn(b"ExecutionManager", body)

    def test_task_events_route(self):
        turn = self._json("POST", "/api/workspace/turn", {"request": "whoami", "cwd": self.tmp.name})
        events = self._json("GET", f"/api/tasks/{turn['task']['id']}/events")
        self.assertTrue(events["events"])
        self.assertEqual(events["task"]["id"], turn["task"]["id"])

    def test_dependencies_inventory_and_tool_proposal(self):
        data = self._json("GET", "/api/dependencies")
        deps = data["dependencies"]
        self.assertFalse(deps["auto_install"])
        self.assertGreater(deps["counts"]["missing"], 0)
        self.assertIn("present", deps)
        self.assertGreaterEqual(len(deps["present"]), 1)
        self.assertTrue(any(str(item.get("id") or "").startswith("data:gguf:") or item.get("id") == "runtime:gguf-engine" for item in deps["items"]))
        # Only the built-in advisor ships, so no agent dependency item may appear.
        self.assertFalse(any(str(item["id"]).startswith("agent:") for item in deps["missing"]),
                         "no third-party agent may surface as a missing dependency")
        nmap = self._json("GET", "/api/dependencies/proposal?id=tool:nmap")
        if not nmap["install"].get("installed"):
            apt = self._json("POST", "/api/dependencies/plan", {"id": "tool:nmap", "cwd": self.tmp.name})
            self.assertTrue(apt["planned"])
            self.assertEqual(apt["plan"]["kind"], "package_operation")
            self.assertFalse(apt["auto_install"])

    def test_custom_dependency_package_plan_is_typed_and_hostile_input_is_rejected(self):
        planned = self._json("POST", "/api/dependencies/plan", {"package": "ripgrep", "cwd": self.tmp.name})
        self.assertTrue(planned["planned"])
        self.assertEqual(planned["install"]["apt_package"], "ripgrep")
        self.assertEqual(planned["plan"]["kind"], "package_operation")
        mutation = planned["plan"]["commands"][-2]
        self.assertEqual(mutation["argv"], ["apt-get", "--assume-yes", "--no-remove", "install", "ripgrep"])
        self.assertEqual(mutation["privilege"], "root-required")
        for hostile in ("curl | sh", "../evil", "packages", "x;id", "http://example.test/a"):
            denied = self._json("POST", "/api/dependencies/plan", {"package": hostile, "cwd": self.tmp.name}, expected=422)
            self.assertEqual(denied["error"]["code"], "invalid_plan")
        both = self._json("POST", "/api/dependencies/plan", {"id": "tool:nmap", "package": "ripgrep", "cwd": self.tmp.name}, expected=422)
        self.assertEqual(both["error"]["code"], "invalid_plan")

    def test_dependency_plan_opens_same_state_in_secure_interactive_terminal(self):
        ordinary = self._json("POST", "/api/plan", {"request": "whoami", "cwd": self.tmp.name})["plan"]
        denied = self._json("POST", "/api/dependencies/execute", {"plan_id": ordinary["id"]}, expected=422)
        self.assertIn("reviewed apt", denied["error"]["message"])
        self._json("POST", "/api/dependencies/execute", {"plan_id": "not-a-plan"}, expected=422)

        planned = self._json("POST", "/api/dependencies/plan", {"package": "ripgrep", "cwd": self.tmp.name})
        self.assertTrue(planned["planned"])
        plan_id = planned["plan"]["id"]
        opened = self._json("POST", "/api/dependencies/execute", {"plan_id": plan_id, "cols": 90, "rows": 28}, expected=201)
        session_id = opened["session"]["id"]
        self.assertEqual(opened["session"]["command"][-2:], ["run", plan_id])
        self.assertTrue(opened["interactive_confirmation"])
        duplicate = self._json("POST", "/api/dependencies/execute", {"plan_id": plan_id}, expected=422)
        self.assertIn("active installation terminal", duplicate["error"]["message"])

        deadline = time.monotonic() + 8
        output = ""
        while time.monotonic() < deadline:
            payload = self._json("GET", f"/api/sessions/{session_id}/events?since=0")
            output = "".join(item.get("data", "") for item in payload.get("events", []))
            if "Approve this exact plan" in output or payload.get("session", {}).get("status") != "running":
                break
            time.sleep(0.05)
        self.assertIn("Approve this exact plan", output, output)
        self.assertIn(plan_id, output)
        self._json("POST", f"/api/sessions/{session_id}/kill", {}, expected=202)

    def test_turn_includes_observation_and_episode_route(self):
        turn = self._json("POST", "/api/workspace/turn", {"request": "whoami", "cwd": self.tmp.name})
        self.assertTrue(turn.get("observation"))
        self.assertTrue(turn["observation"].get("untrusted_output"))
        self.assertIn("vortex-local", (turn.get("council") or {}).get("selected") or [])
        episode = self._json("GET", f"/api/tasks/{turn['task']['id']}/episode")
        self.assertEqual(episode["task"]["id"], turn["task"]["id"])
        self.assertIsNotNone(episode.get("observation"))

    def test_get_plan_redacts_approval_token(self):
        planned = self._json("POST", "/api/plan", {"request": "whoami", "cwd": self.tmp.name})
        self.assertTrue(planned["plan"]["approval_token"])
        fetched = self._json("GET", f"/api/plans/{planned['plan']['id']}")
        self.assertNotIn("approval_token", fetched["plan"])

    def test_execute_without_token_is_rejected(self):
        planned = self._json("POST", "/api/plan", {"request": "whoami", "cwd": self.tmp.name})
        denied = self._json("POST", "/api/execute", {"plan_id": planned["plan"]["id"], "confirm": True, "allow_root": True}, expected=422)
        self.assertEqual(denied["error"]["code"], "invalid_plan")

    def test_http_execute_cannot_grant_root_override(self):
        planned = self._json("POST", "/api/plan", {"request": "whoami", "cwd": self.tmp.name})["plan"]
        with patch("backend.vortex_backend.os.getuid", return_value=0):
            denied = self._json("POST", "/api/execute", {
                "plan_id": planned["id"],
                "confirm": True,
                "approval_token": planned["approval_token"],
                "allow_root": True,
            }, expected=403)
        self.assertEqual(denied["error"]["code"], "confirmation_or_privilege")

    def test_http_backup_stays_inside_data_root(self):
        outside = self._json("POST", "/api/store/backup", {"destination": "/tmp/vortex-exfil.db"}, expected=201)
        path = Path(outside["backup"]["path"])
        self.assertTrue(str(path).startswith(self.tmp.name))
        self.assertIn("/backups/", str(path) + "/")
        self.assertEqual(path.name, "vortex-exfil.db")
        self.assertNotEqual(path.resolve(), Path("/tmp/vortex-exfil.db").resolve())
        self.assertTrue(path.is_file())

    def test_http_rejects_non_object_json_and_string_confirm(self):
        data = json.dumps(["whoami"]).encode()
        request = urllib.request.Request(self.base + "/api/workspace/turn", data=data, method="POST", headers={"Content-Type": "application/json", "X-Vortex-Token": self.test_token})
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                status = response.status
                payload = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            try:
                status = exc.code
                payload = json.loads(exc.read())
            finally:
                exc.close()
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "invalid_plan")
        planned = self._json("POST", "/api/plan", {"request": "whoami", "cwd": self.tmp.name})
        denied = self._json("POST", "/api/execute", {
            "plan_id": planned["plan"]["id"],
            "confirm": "true",
            "approval_token": planned["plan"]["approval_token"],
        }, expected=403)
        self.assertEqual(denied["error"]["code"], "confirmation_or_privilege")

    def test_http_rejects_non_string_cwd_and_non_integer_prune(self):
        bad_cwd = self._json("POST", "/api/workspace/turn", {"request": "whoami", "cwd": 1}, expected=422)
        self.assertEqual(bad_cwd["error"]["code"], "invalid_plan")
        bad_prune = self._json("POST", "/api/store/prune", {"history_days": ["forever"]}, expected=422)
        self.assertEqual(bad_prune["error"]["code"], "invalid_plan")
        ok_prune = self._json("POST", "/api/store/prune", {"history_days": 30, "output_days": 7})
        self.assertEqual(ok_prune["prune"]["history_days"], 30)

    def test_session_rejects_missing_cwd_as_invalid_plan(self):
        payload = self._json("POST", "/api/sessions", {
            "name": "bad-cwd",
            "cwd": "/definitely/missing/vortex-session-dir",
            "cols": 80,
            "rows": 24,
        }, expected=422)
        self.assertEqual(payload["error"]["code"], "invalid_plan")
        self.assertIn("working directory", payload["error"]["message"].lower())

    def test_http_artifact_analyze_stays_inside_data_root(self):
        outside = Path("/etc/hosts")
        if not outside.is_file():
            self.skipTest("/etc/hosts is not present")
        payload = self._json("POST", "/api/artifacts/analyze", {"path": str(outside), "kind": "text"}, expected=422)
        self.assertEqual(payload["error"]["code"], "invalid_plan")
        self.assertIn("allowed", payload["error"]["message"].lower())

    def test_secret_values_never_returned(self):
        saved = self._json("POST", "/api/secrets", {"slot": "ollama_token", "value": "sk-never-echo"})
        self.assertIsNone(saved["secrets"]["values"])
        self.assertIn("ollama_token", saved["secrets"]["configured"])
        listed = self._json("GET", "/api/secrets")
        self.assertIsNone(listed["secrets"]["values"])
        serialized = json.dumps(listed)
        self.assertNotIn("sk-never-echo", serialized)

    def test_http_rejects_non_string_session_input_and_bool_size(self):
        bad_input = self._json("POST", "/api/sessions/deadbeef/input", {"data": ["whoami"]}, expected=422)
        self.assertEqual(bad_input["error"]["code"], "invalid_plan")
        missing = self._json("POST", "/api/sessions/deadbeef/input", {}, expected=422)
        self.assertEqual(missing["error"]["code"], "invalid_plan")
        bad_cols = self._json("POST", "/api/sessions", {"name": "x", "cwd": self.tmp.name, "cols": True, "rows": 30}, expected=422)
        self.assertEqual(bad_cols["error"]["code"], "invalid_plan")
        bad_slot = self._json("POST", "/api/secrets", {"slot": 1, "value": "x"}, expected=422)
        self.assertEqual(bad_slot["error"]["code"], "invalid_plan")

    def test_http_settings_reject_string_booleans(self):
        # Config home is already isolated per-test in setUp; settings writes
        # land in the temp XDG_CONFIG_HOME and can never touch the operator's
        # real ~/.config/vortex/settings.json.
        denied = self._json("POST", "/api/settings", {"offline": "false"}, expected=422)
        self.assertEqual(denied["error"]["code"], "invalid_plan")
        saved = self._json("POST", "/api/settings", {"offline": True, "profile": "safe"})
        self.assertTrue(saved["settings"]["offline"])
        self.assertFalse(saved["settings"]["auto_low_risk"])

    def test_http_report_delete_route(self):
        report = self.handler.workspace.save_report({"title": "route test"})
        listed = self._json("GET", "/api/reports")
        self.assertTrue(any(item["id"] == report["id"] for item in listed["reports"]))
        deleted = self._json("POST", f"/api/reports/{report['id']}/delete", {})
        self.assertTrue(deleted["deleted"])
        missing = self._json("POST", "/api/reports/does-not-exist/delete", {}, expected=404)
        self.assertEqual(missing["error"]["code"], "not_found")

    def test_http_report_rename_and_edit_routes(self):
        report = self.handler.workspace.save_report({
            "title": "http report",
            "body": {"markdown": "observed evidence"},
        })
        renamed = self._json("POST", f"/api/reports/{report['id']}/rename", {"title": "Renamed via HTTP"})
        self.assertEqual(renamed["report"]["title"], "Renamed via HTTP")
        edited = self._json("POST", f"/api/reports/{report['id']}/edit", {"notes": "operator note"})
        self.assertEqual(edited["report"]["body"]["operator_notes"], "operator note")
        self.assertEqual(edited["report"]["body"]["markdown"], "observed evidence")
        missing = self._json("POST", "/api/reports/does-not-exist/rename", {"title": "x"}, expected=404)
        self.assertEqual(missing["error"]["code"], "not_found")
        empty = self._json("POST", f"/api/reports/{report['id']}/rename", {"title": "  "}, expected=422)
        self.assertEqual(empty["error"]["code"], "invalid_plan")

    def test_http_rejects_coerced_plan_id_targets_and_artifact_path(self):
        planned = self._json("POST", "/api/plan", {"request": "whoami", "cwd": self.tmp.name})
        bad_plan = self._json("POST", "/api/execute", {"plan_id": 1, "confirm": True, "approval_token": planned["plan"]["approval_token"]}, expected=422)
        self.assertEqual(bad_plan["error"]["code"], "invalid_plan")
        bad_targets = self._json("POST", "/api/engagements", {"name": "lab", "authorization": "t", "targets": [1]}, expected=422)
        self.assertEqual(bad_targets["error"]["code"], "invalid_plan")
        bad_path = self._json("POST", "/api/artifacts/analyze", {"path": 1, "kind": "text"}, expected=422)
        self.assertEqual(bad_path["error"]["code"], "invalid_plan")

    def test_http_rejects_oversized_request_text(self):
        denied = self._json("POST", "/api/workspace/turn", {"request": "whoami " + ("x" * 8000), "cwd": self.tmp.name}, expected=422)
        self.assertEqual(denied["error"]["code"], "invalid_plan")

    def test_http_rejects_oversized_query_strings(self):
        huge = "a" * 201
        denied = self._json("GET", f"/api/tools/route?q={huge}", expected=422)
        self.assertEqual(denied["error"]["code"], "invalid_plan")
        ok = self._json("GET", "/api/tools/route?q=disk")
        self.assertEqual(ok["route"]["adapter_id"], "linux.filesystem.usage")

    def test_http_rejects_non_integer_session_since(self):
        denied = self._json("GET", "/api/sessions/deadbeef/events?since=abc", expected=422)
        self.assertEqual(denied["error"]["code"], "invalid_plan")
        negative = self._json("GET", "/api/sessions/deadbeef/events?since=-1", expected=422)
        self.assertEqual(negative["error"]["code"], "invalid_plan")
        huge = self._json("GET", "/api/sessions/deadbeef/events?since=" + ("9" * 17), expected=422)
        self.assertEqual(huge["error"]["code"], "invalid_plan")
        stream_denied = self._json("GET", "/api/sessions/deadbeef/stream?since=abc", expected=422)
        self.assertEqual(stream_denied["error"]["code"], "invalid_plan")

    def test_session_stream_resumes_after_requested_sequence(self):
        session_id = "stream-replay"
        at = vtx_backend.now_iso()
        self.store.save_session({
            "id": session_id, "name": "replay", "shell": "/bin/sh", "cwd": self.tmp.name,
            "command": ["/bin/sh"], "pid": None, "cols": 80, "rows": 24,
            "status": "exited", "started_at": at, "ended_at": at, "last_activity": at,
            "exit_code": 0, "signal": None, "termination_reason": "exit",
        })
        self.store.save_session_event(session_id, {"seq": 1, "at": at, "stream": "pty", "data": "first"})
        self.store.save_session_event(session_id, {"seq": 2, "at": at, "stream": "pty", "data": "second"})
        status, headers, body = self._raw("GET", f"/api/sessions/{session_id}/stream?since=1", headers={"X-Vortex-Token": self.test_token})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/event-stream")
        event = json.loads(body.decode().split("data: ", 1)[1].split("\n\n", 1)[0])
        self.assertEqual([item["seq"] for item in event["events"]], [2])

    def test_http_rejects_unknown_report_format(self):
        denied = self._json("GET", "/api/reports/system?format=exe", expected=422)
        self.assertEqual(denied["error"]["code"], "invalid_plan")
        ok = self._json("GET", "/api/reports/system?format=json")
        self.assertEqual(ok["product"], "Vortex Terminal")
        self.assertEqual(ok["kind"], "system")

    def test_host_tools_and_license_routes(self):
        data = self._json("GET", "/api/tools/host")
        self.assertIn("host_tools", data)
        self.assertIn("counts", data["host_tools"])
        self.assertGreater(data["host_tools"]["counts"]["path_executables"], 0)
        self.assertFalse(data["host_tool_access"])
        license_doc = self._json("GET", "/api/license")
        self.assertEqual(license_doc["spdx"], "MIT")
        self.assertIn("MIT License", license_doc["license"])
        caps = self._json("GET", "/api/capabilities")
        self.assertIn("host-tool-discovery", caps["implemented"])
        self.assertIn("android-apk-client", caps["implemented"])
        self.assertEqual(caps["license"], "MIT")
        rescanned = self._json("POST", "/api/tools/host/rescan", {}, expected=200, timeout=20)
        self.assertIn("host_tools", rescanned)
        self.assertGreaterEqual(rescanned["host_tools"]["counts"]["path_executables"], data["host_tools"]["counts"]["path_executables"])

    def test_provider_select_policy_matrix(self):
        # Pinning an eligible provider WITHOUT a model must work even before
        # any catalog discovery (per-model $0 is re-enforced at dispatch).
        picked = self._json("POST", "/api/providers/select", {"provider_id": "gemini-1"})
        self.assertEqual(picked["selected"]["provider"], "gemini-1")
        # Unknown-pricing providers stay blocked under free-only mode.
        denied = self._json("POST", "/api/providers/select", {"provider_id": "zai"}, expected=403)
        self.assertEqual(denied["error"]["code"], "blocked_by_policy")
        # An explicit model with unverified pricing stays blocked too.
        denied = self._json("POST", "/api/providers/select",
                            {"provider_id": "gemini-1", "model": "gemini-2.5-pro"}, expected=403)
        self.assertEqual(denied["error"]["code"], "blocked_by_policy")
        # Unknown provider ids are a clean validation error, never a 500.
        bad = self._json("POST", "/api/providers/select", {"provider_id": "bogus"}, expected=422)
        self.assertEqual(bad["error"]["code"], "invalid_plan")
        # Back to automatic fallback routing.
        auto = self._json("POST", "/api/providers/select", {"provider_id": "auto"})
        self.assertEqual(auto["selected"]["provider"], "auto")
        snapshot = self._json("GET", "/api/providers")
        self.assertEqual(snapshot["providers"]["conversation_provider"], "auto")
        self.assertTrue(snapshot["providers"]["free_only"])

    def test_capabilities_advertise_provider_layer(self):
        caps = self._json("GET", "/api/capabilities")
        self.assertIn("multi-provider-ai", caps["implemented"])
        self.assertIn("free-only-mode", caps["implemented"])
        self.assertIn("conversational-routing", caps["implemented"])

    def test_mobile_apk_sync_then_download(self):
        built = self._json("POST", "/api/mobile/apk", {}, expected=201, timeout=30)
        self.assertTrue(built["apk"]["ok"])
        self.assertEqual(built["apk"]["license"], "MIT")
        self.assertIn("classes.dex", built["apk"]["contents"])
        request = urllib.request.Request(self.base + "/api/mobile/apk/download", headers={"X-Vortex-Token": self.test_token})
        with urllib.request.urlopen(request, timeout=20) as response:
            self.assertEqual(response.status, 200)
            body = response.read()
            self.assertGreater(len(body), 1000)
            self.assertEqual(len(body), int(response.headers["Content-Length"]))
            self.assertEqual(len(body), built["apk"]["size_bytes"])
            self.assertTrue(response.headers.get("Content-Type", "").startswith("application/vnd.android.package-archive"))
            self.assertEqual(body[:4], b"PK\x03\x04")

    def test_desktop_deb_sync_then_download(self):
        built = self._json("POST", "/api/desktop/deb", {}, expected=201, timeout=30)
        self.assertTrue(built["deb"]["ok"])
        request = urllib.request.Request(self.base + "/api/desktop/deb/download", headers={"X-Vortex-Token": self.test_token})
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(len(body), int(response.headers["Content-Length"]))
            self.assertEqual(len(body), built["deb"]["size_bytes"])
            self.assertTrue(response.headers.get("Content-Type", "").startswith("application/vnd.debian.binary-package"))
            self.assertTrue(body.startswith(b"!<arch>\n"))

    def test_complete_task_requires_bound_terminal_operation(self):
        denied = self._json("POST", "/api/operations/missing/complete-task", {"task_id": "VTX-none"}, expected=404)
        self.assertEqual(denied["error"]["code"], "not_found")
        missing_id = self._json("POST", "/api/operations/missing/complete-task", {}, expected=422)
        self.assertEqual(missing_id["error"]["code"], "invalid_plan")

        planned = self._json("POST", "/api/plan", {"request": "whoami", "cwd": self.tmp.name})["plan"]
        task = self.handler.workspace.create_task("whoami")
        operation = {
            "id": "active-completion-test", "plan_id": planned["id"], "started_at": vtx_backend.now_iso(),
            "ended_at": None, "status": "running", "commands": [], "workers": [],
        }
        self.store.save_operation(operation)
        self.handler.workspace.update_task(task["id"], plan_id=planned["id"], operation_id=operation["id"], state="EXECUTING")
        active = self._json("POST", f"/api/operations/{operation['id']}/complete-task", {"task_id": task["id"]}, expected=422)
        self.assertIn("active operation", active["error"]["message"])

        operation["status"] = "failed"
        operation["ended_at"] = vtx_backend.now_iso()
        self.store.update_operation(operation)
        unbound = self.handler.workspace.create_task("other")
        mismatch = self._json("POST", f"/api/operations/{operation['id']}/complete-task", {"task_id": unbound["id"]}, expected=422)
        self.assertIn("not bound", mismatch["error"]["message"])

    def test_arbitration_routes_and_feedback(self):
        # 1. Test GET /api/arbitration/history
        history = self._json("GET", "/api/arbitration/history")
        self.assertIn("arbitrations", history)

        # 2. Test saving arbitration and retrieving via GET /api/arbitration/lineage/<message_id>
        conv = self.handler.workspace.create_conversation("Arb Route Test")
        msg = self.handler.workspace.add_message(conv["id"], "vortex", "Historical advice on 4GB RAM.")
        self.handler.workspace.save_arbitration({
            "message_id": msg["id"],
            "conversation_id": conv["id"],
            "request": "How to optimize on 4GB RAM?",
            "decision": "historical",
            "winning_candidate_id": "hist-test-01",
            "historical_contribution": "primary",
            "confidence": 0.96,
            "synthesized": False,
            "rationale": "Matches 4GB RAM host.",
            "candidates": [{"candidate_id": "hist-test-01", "score": 96.0}],
            "lineage": {"node_id": "root", "children": []},
        })

        lineage_resp = self._json("GET", f"/api/arbitration/lineage/{msg['id']}")
        self.assertEqual(lineage_resp["arbitration"]["decision"], "historical")
        self.assertEqual(lineage_resp["arbitration"]["winning_candidate_id"], "hist-test-01")

        # 3. Test POST /api/arbitration/feedback
        fb_resp = self._json("POST", "/api/arbitration/feedback", {
            "candidate_id": "hist-test-01",
            "feedback_type": "accepted",
            "score_delta": 10.0,
            "message_id": msg["id"],
            "comment": "Confirmed working on 4GB host",
        }, expected=201)
        self.assertTrue(fb_resp["saved"])

        # 4. Test 404 for unknown message lineage
        self._json("GET", "/api/arbitration/lineage/non-existent-msg", expected=404)


if __name__ == "__main__":
    unittest.main()
