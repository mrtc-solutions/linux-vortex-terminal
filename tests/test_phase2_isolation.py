"""Phase 2 security tests: real Linux managed execution isolation and env hardening."""
from __future__ import annotations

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

from backend import dependencies, sandbox
from backend import vortex_backend as vtx_backend
from backend.security import guardian
from backend.vortex_backend import ExecutionManager, SessionManager, Store, build_plan


def _wait_op(store: Store, op_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        op = store.get_operation(op_id)
        if op and op.get("status") not in ("started", "running"):
            return op
        time.sleep(0.05)
    raise AssertionError(f"operation {op_id} did not finish within {timeout}s")


def _no_backends() -> dict:
    return {
        "container_runtime": {"available": False, "runtime": None, "state": "unavailable", "path": None, "version": None},
        "bwrap": {"available": False, "path": None, "error": "missing"},
        "unshare": {"available": False, "path": None, "pid_mount": False, "propagation_private": False, "error": "disabled"},
        "prlimit": {"available": False, "path": None, "error": "missing"},
        "setpriv_no_new_privs": {"available": False, "path": None, "error": "missing"},
        "systemd_user_scope": {"available": False, "path": None, "error": "missing"},
    }


class Phase2IsolationUnitTests(unittest.TestCase):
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

    def test_minimal_env_blocks_dangerous_additions_and_preserves_safe_ones(self):
        poison = {
            "PATH": "/tmp/evil",
            "LD_PRELOAD": "/tmp/evil.so",
            "LD_LIBRARY_PATH": "/tmp",
            "LD_AUDIT": "/tmp/audit.so",
            "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
            "PYTHONPATH": "/tmp/evilpy",
            "PYTHONSTARTUP": "/tmp/startup.py",
            "NODE_OPTIONS": "--require /tmp/evil.js",
            "BASH_ENV": "/tmp/evil.sh",
            "ENV": "/tmp/evil.sh",
            "PROMPT_COMMAND": "id",
            "IFS": ":",
            "PERL5OPT": "-Mevil",
            "RUBYOPT": "-revil",
            "JAVA_TOOL_OPTIONS": "-javaagent:/tmp/evil.jar",
            "OPENSSL_CONF": "/tmp/evil.cnf",
            "GIT_SSH_COMMAND": "sh /tmp/evil.sh",
            "VORTEX_SIDECAR_TOKEN": "should-never-leak",
            "HTTP_PROXY": "http://evil:8080",
            "XDG_DATA_HOME": "/tmp/evil-xdg",
            "TMPDIR": "/tmp/evil-tmp",
        }
        safe = {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "DEBIAN_FRONTEND": "noninteractive",
            "NO_COLOR": "1",
        }
        env = vtx_backend.minimal_env(False, {**poison, **safe})
        self.assertEqual(env["PATH"], vtx_backend.CONTROLLED_PATH)
        for key in poison:
            if key == "PATH":
                continue
            self.assertNotIn(key, env, f"dangerous key {key} leaked into minimal_env")
        for key, value in safe.items():
            self.assertEqual(env.get(key), value)

    def test_isolation_status_and_dependency_honesty(self):
        status = sandbox.isolation_status(force=True)
        self.assertIn("container_runtime", status)
        self.assertIn("backends", status)
        self.assertIn("profiles", status)
        self.assertEqual(status["pty_separation"]["execution_surface"], "interactive_pty")
        self.assertFalse(status["pty_separation"]["isolated"])
        self.assertEqual(status["profiles"]["A"]["name"], "ISOLATED_OFFLINE")
        self.assertEqual(status["profiles"]["B"]["state"], sandbox.STATE_RESTRICTED_HOST)
        expected_c = sandbox.STATE_ISOLATED if (status["backends"].get("netns_proxy") or {}).get("available") else sandbox.STATE_BLOCKED
        self.assertEqual(status["profiles"]["C"]["state"], expected_c)
        self.assertEqual(status["profiles"]["D"]["state"], sandbox.STATE_UNSANDBOXED_APPROVED)

        # runtime:docker must stay truthful even when unshare namespaces work.
        deps = dependencies.inventory()
        docker_item = next(item for item in deps["items"] if item["id"] == "runtime:docker")
        expected_container = bool(status["container_runtime"]["available"])
        self.assertEqual(docker_item["installed"], expected_container)

    def test_profile_a_real_kernel_isolation_blocks_network_and_preserves_uid(self):
        info = sandbox.probe_backends()
        if not info["unshare"]["available"] and not info["bwrap"]["available"]:
            self.skipTest("no Linux namespace isolation backend available on this host")

        mgr = ExecutionManager(self.store)
        try:
            # 1) Real host loopback listener MUST be unreachable from Profile A netns.
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            try:
                spec = {
                    "adapter_id": "linux.identity.whoami",
                    "executable": sys.executable,
                    "argv": [
                        sys.executable, "-c",
                        (
                            "import os, socket, json; "
                            "status = open('/proc/self/status').read(); "
                            "nnp = [l.split()[1] for l in status.splitlines() if l.startswith('NoNewPrivs:')]; "
                            "net_blocked = False; "
                            f"s = socket.socket(); s.settimeout(1.0); "
                            f"exec('try:\\n s.connect((\"127.0.0.1\", {port}))\\nexcept OSError:\\n net_blocked = True'); "
                            "print(json.dumps({'uid': os.getuid(), 'nnp': nnp, 'net_blocked': net_blocked}))"
                        ),
                    ],
                    "cwd": self.tmp.name,
                    "display": "isolation self-test",
                    "executable_identity": {"realpath": sys.executable, "version": "test"},
                    "network_class": "no-network",
                    "privilege": "user",
                    "timeout_seconds": 10,
                    "output_cap_bytes": 16384,
                }
                iso = sandbox.IsolationManager().prepare(spec["argv"], spec)
                self.assertTrue(iso["allowed"], iso)
                self.assertEqual(iso["profile"], sandbox.PROFILE_A)
                self.assertEqual(iso["state"], sandbox.STATE_ISOLATED)
                self.assertFalse(iso["downgraded"])
                self.assertIn("netns", iso["controls"])
                self.assertIn("no_new_privs", iso["controls"])
                self.assertIn("prlimit", iso["controls"])

                proc = subprocess.run(
                    iso["argv"], cwd=self.tmp.name, env=vtx_backend.minimal_env(False),
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                observed = json.loads(proc.stdout.strip())
                self.assertEqual(observed["uid"], os.getuid(), "userns must preserve real UID rather than faking root")
                self.assertEqual(observed["nnp"], ["1"], "kernel NoNewPrivs must be enabled")
                self.assertTrue(observed["net_blocked"], "Profile A must isolate host loopback and network")
            finally:
                listener.close()
        finally:
            mgr.shutdown()

    def test_profile_a_pid_namespace_isolation(self):
        info = sandbox.probe_backends()
        if not info["unshare"].get("pid_mount") and not info["bwrap"]["available"]:
            self.skipTest("PID namespace mount-proc unavailable")
        ps_bin = shutil.which("ps")
        if not ps_bin:
            self.skipTest("ps unavailable")
        spec = {
            "adapter_id": "linux.test.offline",
            "network_class": "no-network",
            "privilege": "user",
            "cwd": self.tmp.name,
            "timeout_seconds": 10,
        }
        iso = sandbox.IsolationManager().prepare([ps_bin, "-eo", "pid,comm"], spec)
        self.assertEqual(iso["state"], sandbox.STATE_ISOLATED)
        self.assertIn("pidns", iso["controls"])
        proc = subprocess.run(iso["argv"], cwd=self.tmp.name, env=vtx_backend.minimal_env(False), capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()][1:]
        self.assertLessEqual(len(lines), 2, f"expected isolated PID namespace, saw: {lines}")

    def test_fail_safe_states_never_silently_downgrade(self):
        iso_mgr = sandbox.IsolationManager()
        empty = _no_backends()

        # 1) Profile A with no backends -> BLOCKED_ISOLATION_UNAVAILABLE.
        spec_a = {"adapter_id": "linux.identity.whoami", "network_class": "no-network", "privilege": "user", "cwd": self.tmp.name}
        res_a = iso_mgr.prepare(["/usr/bin/whoami"], spec_a, backends=empty)
        self.assertFalse(res_a["allowed"])
        self.assertEqual(res_a["state"], sandbox.STATE_BLOCKED)
        self.assertEqual(res_a["argv"], [])

        # 2) Strict adapter (linux.host.tool) stays BLOCKED even with allow_restricted_fallback=True.
        spec_host = {"adapter_id": "linux.host.tool", "network_class": "no-network", "privilege": "user", "cwd": self.tmp.name}
        res_host = iso_mgr.prepare(["/usr/bin/echo", "hi"], spec_host, allow_restricted_fallback=True, backends=empty)
        self.assertFalse(res_host["allowed"])
        self.assertEqual(res_host["state"], sandbox.STATE_BLOCKED)

        # 3) Explicit allow_restricted_fallback on non-strict adapter -> RESTRICTED_HOST_EXECUTION (downgraded=True).
        res_fb = iso_mgr.prepare(["/usr/bin/whoami"], spec_a, allow_restricted_fallback=True, backends=empty)
        self.assertTrue(res_fb["allowed"])
        self.assertEqual(res_fb["state"], sandbox.STATE_RESTRICTED_HOST)
        self.assertTrue(res_fb["downgraded"])

        # 4) Caller cannot request Profile B to weaken a no-network adapter.
        self.assertEqual(iso_mgr.select_profile(spec_a, requested_profile=sandbox.PROFILE_B), sandbox.PROFILE_A)

        # 5) Caller cannot request Profile D silently without allow_unsandboxed=True.
        self.assertEqual(iso_mgr.select_profile(spec_a, requested_profile=sandbox.PROFILE_D), sandbox.PROFILE_A)

        # 6) Profile B stays RESTRICTED_HOST_EXECUTION (never falsely ISOLATED).
        spec_b = {"adapter_id": "linux.process.list", "network_class": "no-network", "privilege": "user", "cwd": self.tmp.name}
        res_b = iso_mgr.prepare(["/usr/bin/ps"], spec_b)
        self.assertTrue(res_b["allowed"])
        self.assertEqual(res_b["profile"], sandbox.PROFILE_B)
        self.assertEqual(res_b["state"], sandbox.STATE_RESTRICTED_HOST)

        # 7) Profile C fails closed.
        res_c = iso_mgr.prepare(["/usr/bin/curl"], spec_b, requested_profile=sandbox.PROFILE_C)
        self.assertFalse(res_c["allowed"])
        self.assertEqual(res_c["state"], sandbox.STATE_BLOCKED)

        # 8) Profile D requires explicit approval.
        spec_d = {"adapter_id": "linux.packages.apt", "network_class": "outbound-read", "privilege": "root-required", "cwd": self.tmp.name}
        res_d_denied = iso_mgr.prepare(["/usr/bin/apt-get", "update"], spec_d)
        self.assertFalse(res_d_denied["allowed"])
        self.assertEqual(res_d_denied["state"], sandbox.STATE_BLOCKED)
        res_d_ok = iso_mgr.prepare(["/usr/bin/apt-get", "update"], spec_d, privileged_approved=True)
        self.assertTrue(res_d_ok["allowed"])
        self.assertEqual(res_d_ok["state"], sandbox.STATE_UNSANDBOXED_APPROVED)
        self.assertTrue(res_d_ok["downgraded"])

    def test_bwrap_binds_tmp_cwd_read_only_without_exposing_tmp(self):
        fake_backends = _no_backends()
        fake_backends["bwrap"] = {"available": True, "path": "/usr/bin/bwrap", "error": None}
        iso_mgr = sandbox.IsolationManager()
        spec = {"adapter_id": "linux.system.identity", "network_class": "no-network", "privilege": "user"}

        sub = Path(self.tmp.name) / "work"
        sub.mkdir(parents=True, exist_ok=True)
        real_sub = os.path.realpath(str(sub))
        res_tmp = iso_mgr.prepare(["/usr/bin/whoami"], {**spec, "cwd": str(sub)}, backends=fake_backends)
        argv = res_tmp["argv"]
        self.assertTrue(res_tmp["allowed"])
        self.assertEqual(res_tmp["backend"], "bwrap")
        tmpfs_idx = argv.index("--tmpfs")
        ro_bind_sub = [i for i in range(len(argv) - 2) if argv[i:i + 3] == ["--ro-bind", real_sub, real_sub]]
        self.assertEqual(len(ro_bind_sub), 1, argv)
        self.assertGreater(ro_bind_sub[0], tmpfs_idx)
        chdir_idx = argv.index("--chdir")
        self.assertEqual(argv[chdir_idx + 1], real_sub)
        self.assertGreater(chdir_idx, ro_bind_sub[0])

        res_root_tmp = iso_mgr.prepare(["/usr/bin/whoami"], {**spec, "cwd": "/tmp"}, backends=fake_backends)
        self.assertFalse(any(res_root_tmp["argv"][i:i + 3] == ["--ro-bind", "/tmp", "/tmp"] for i in range(len(res_root_tmp["argv"]) - 2)))

        home_cwd = os.path.realpath(str(Path(__file__).resolve().parent))
        res_outside = iso_mgr.prepare(["/usr/bin/whoami"], {**spec, "cwd": home_cwd}, backends=fake_backends)
        self.assertFalse(any(res_outside["argv"][i:i + 3] == ["--ro-bind", home_cwd, home_cwd] for i in range(len(res_outside["argv"]) - 2)))

    def test_execution_manager_records_isolation_and_blocks_when_unavailable(self):
        mgr = ExecutionManager(self.store)
        try:
            plan = build_plan(self.store, "whoami", self.tmp.name)
            # Guardian reports isolation profile without weakening checks.
            verdict = guardian.evaluate(plan, {"profile": "safe"})
            self.assertEqual(verdict["isolation_profiles"], [sandbox.PROFILE_A])

            op = mgr.start(plan, confirm=True, approval_token=plan["approval_token"])
            finished = _wait_op(self.store, op["id"])
            self.assertEqual(finished["status"], "succeeded", finished)
            cmd = finished["commands"][0]
            self.assertEqual(cmd["isolation"]["profile"], sandbox.PROFILE_A)
            self.assertEqual(cmd["isolation"]["state"], sandbox.STATE_ISOLATED)
            self.assertFalse(cmd["isolation"]["downgraded"])

            # Verify audit records execution_isolation_applied.
            with self.store.connect() as db:
                events = [r[0] for r in db.execute("SELECT event_type FROM audit_events ORDER BY sequence")]
            self.assertIn("execution_isolation_applied", events)
            self.assertTrue(self.store.verify_audit()["valid"])

            # Simulate unavailable isolation backend -> MUST block end-to-end and NOT execute target.
            plan2 = build_plan(self.store, "whoami", self.tmp.name)
            with patch("backend.sandbox.probe_backends", return_value=_no_backends()):
                op2 = mgr.start(plan2, confirm=True, approval_token=plan2["approval_token"])
                finished2 = _wait_op(self.store, op2["id"])
            self.assertEqual(finished2["status"], "unavailable")
            self.assertEqual(finished2["commands"][0]["termination_reason"], sandbox.STATE_BLOCKED)
            self.assertEqual(finished2["commands"][0]["isolation"]["state"], sandbox.STATE_BLOCKED)
            self.assertEqual(finished2["commands"][0]["stdout"], "")
            with patch("backend.sandbox.probe_backends", return_value=_no_backends()), \
                 patch("backend.vortex_backend.subprocess.Popen") as mock_popen:
                blocked = mgr._run_one(plan2["commands"][0], "op-unit-blocked")
            mock_popen.assert_not_called()
            self.assertEqual(blocked["termination_reason"], sandbox.STATE_BLOCKED)
            with self.store.connect() as db:
                events2 = [r[0] for r in db.execute("SELECT event_type FROM audit_events ORDER BY sequence")]
            self.assertIn("execution_isolation_blocked", events2)
        finally:
            mgr.shutdown()

    def test_pty_sessions_explicitly_marked_separate_from_isolation(self):
        sessions = SessionManager(self.store, idle_seconds=60)
        try:
            created = sessions.create(cwd_raw=self.tmp.name, command=["/bin/true"])
            self.assertEqual(created["execution_surface"], "interactive_pty")
            self.assertEqual(created["isolation_state"], sandbox.STATE_UNSANDBOXED_APPROVED)
            self.assertFalse(created["pty_isolated"])
            listed = self.store.list_sessions()
            self.assertTrue(any(s["id"] == created["id"] and s["execution_surface"] == "interactive_pty" and not s["pty_isolated"] for s in listed))
            fetched = self.store.get_session_record(created["id"])
            self.assertEqual(fetched["execution_surface"], "interactive_pty")
            self.assertFalse(fetched["pty_isolated"])
            with self.store.connect() as db:
                rows = [json.loads(r[0]) for r in db.execute("SELECT payload_json FROM audit_events WHERE event_type='session_started'")]
            self.assertTrue(any(r.get("execution_surface") == "interactive_pty" and r.get("pty_isolated") is False for r in rows))
        finally:
            sessions.shutdown()

    def test_wrap_with_no_new_privs_enforces_kernel_flag(self):
        wrapped, controls = sandbox.wrap_with_no_new_privs([sys.executable, "-c", "print([l.split()[1] for l in open('/proc/self/status') if l.startswith('NoNewPrivs:')][0])"])
        if "no_new_privs" not in controls:
            self.skipTest("setpriv --no-new-privs unavailable")
        proc = subprocess.run(wrapped, capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "1")


if __name__ == "__main__":
    unittest.main()
