"""Phase 3 security tests: typed host adapters, schema validation, and Guardian gate hardening."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import adapter_registry
from backend.security import guardian
from backend.tools import host_adapters, hostscan
from backend.vortex_backend import ExecutionManager, Store, plan_requires_engagement


class Phase3TypedAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cwd = Path(self.tmp.name)
        os.environ["VORTEX_DATA_DIR"] = str(self.cwd / "data")
        cfg = self.cwd / "cfg"
        cfg.mkdir(parents=True, exist_ok=True)
        self._prev_cfg = os.environ.get("VORTEX_CONFIG_DIR")
        os.environ["VORTEX_CONFIG_DIR"] = str(cfg)
        self.store = Store(self.cwd / "data" / "vortex.db")

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("VORTEX_DATA_DIR", None)
        if self._prev_cfg is None:
            os.environ.pop("VORTEX_CONFIG_DIR", None)
        else:
            os.environ["VORTEX_CONFIG_DIR"] = self._prev_cfg

    def test_all_typed_adapters_registered_in_manifest_and_guardian(self):
        known_guardian = guardian.LOW_ADAPTERS | guardian.HIGH_ADAPTERS
        for tool, schema in host_adapters.TYPED_HOST_ADAPTERS.items():
            aid = schema["adapter_id"]
            self.assertIn(aid, adapter_registry.ADAPTER_MANIFESTS, tool)
            self.assertIn(aid, known_guardian, tool)
            self.assertTrue(adapter_registry.ADAPTER_MANIFESTS[aid].get("schema_validated"), aid)

        # linux.host.tool is deprecated, disabled, and in HIGH_ADAPTERS.
        manifest = adapter_registry.ADAPTER_MANIFESTS["linux.host.tool"]
        self.assertTrue(manifest.get("deprecated"))
        self.assertFalse(manifest.get("enabled"))
        self.assertIn("linux.host.tool", guardian.HIGH_ADAPTERS)

        # MEDIUM-8: dmesg, lspci, fdisk, parted are cataloged.
        for name in ("dmesg", "lspci", "fdisk", "parted"):
            self.assertIn(name, adapter_registry.TOOL_CATALOG)

    def test_discovery_is_strictly_separated_from_execution_permission(self):
        scan = hostscan.scan_host_tools(persist=False, use_cache=False)
        self.assertGreater(scan["counts"]["path_executables"], 0)
        for entry in scan["tools"]:
            self.assertTrue(entry["discovered"])
            self.assertFalse(entry["execution_permitted"])
            self.assertTrue(entry["schema_validation_required"])
            if entry["typed_adapter_available"]:
                self.assertTrue(entry["adapter_id"])
            else:
                self.assertIsNone(entry["adapter_id"])

    def test_help_only_excludes_short_flags_and_bare_invocation(self):
        found = {"wpscan": "/usr/bin/wpscan", "curl": "/usr/bin/curl", "customtool": "/usr/bin/customtool"}
        # Bare invocation is NOT help-only.
        bare = hostscan.match_request("wpscan", found)
        self.assertEqual(bare["status"], "clarified")
        # -v and -h are NOT help-only.
        dash_v = hostscan.match_request("run curl -v", found)
        self.assertNotEqual(dash_v.get("adapter_id"), "linux.host.help")
        dash_h = hostscan.match_request("run customtool -h", found)
        self.assertEqual(dash_h["status"], "clarified")
        # Explicit --help and --version remain local help probes.
        help_ok = hostscan.match_request("customtool --help", found)
        self.assertEqual(help_ok["status"], "ok")
        self.assertEqual(help_ok["adapter_id"], "linux.host.help")
        self.assertEqual(help_ok["network_class"], "no-network")
        ver_ok = hostscan.match_request("customtool --version", found)
        self.assertEqual(ver_ok["status"], "ok")
        self.assertEqual(ver_ok["adapter_id"], "linux.host.help")

    def test_kali_tools_require_explicit_run_cue_or_first_token(self):
        found = {"nmap": "/usr/bin/nmap", "wpscan": "/usr/bin/wpscan"}
        self.assertIsNone(hostscan.match_request("check my nmap notes file", found))
        self.assertIsNone(hostscan.match_request("read about wpscan options", found))
        ok = hostscan.match_request("run wpscan --url https://lab.example.test", found)
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["adapter_id"], "security.wpscan.audit")

    def test_expanded_denylist_wrappers_and_interpreters(self):
        for tool in ("unlink", "truncate", "env", "xargs", "find", "unshare", "nsenter", "chroot", "setpriv", "systemctl", "mount", "fdisk", "parted", "kill"):
            res = hostscan.match_request(f"run {tool} --help", {tool: f"/usr/bin/{tool}"})
            self.assertEqual(res["status"], "rejected", tool)
        for interp in ("deno", "bun", "julia", "elixir"):
            res = hostscan.match_request(f"run {interp} -e 1", {interp: f"/usr/bin/{interp}"})
            self.assertEqual(res["status"], "clarified", interp)
        self.assertIsNone(hostscan.parse_host_argv("lynis --help\nwhoami", "lynis"))

    def test_generic_linux_host_tool_never_returned_and_blocked_in_guardian_and_executor(self):
        found = {"unusual-scanner": "/usr/bin/unusual-scanner"}
        res = hostscan.match_request("run unusual-scanner --target example.test", found)
        self.assertEqual(res["status"], "clarified")
        self.assertIn("typed adapter", res["reason"].lower())

        forged_plan = {
            "commands": [{
                "adapter_id": "linux.host.tool",
                "display": "unusual-scanner --target example.test",
                "argv": ["unusual-scanner", "--target", "example.test"],
                "network_class": "outbound-read",
                "risk": "high",
                "privilege": "user",
            }],
            "scope": {"targets": ["example.test"]},
        }
        verdict = guardian.evaluate(forged_plan, {"profile": "expert"}, {"status": "active", "expires_at": "2099-01-01T00:00:00+00:00", "targets": ["example.test"]})
        self.assertTrue(verdict["blocked"])
        self.assertTrue(any("linux.host.tool" in r for r in verdict["reasons"]))

        mgr = ExecutionManager(self.store)
        try:
            spec = {
                "adapter_id": "linux.host.tool",
                "adapter_version": "1",
                "executable": "/usr/bin/echo",
                "argv": ["/usr/bin/echo", "nope"],
                "display": "echo nope",
                "cwd": str(self.cwd),
                "executable_identity": {"realpath": "/usr/bin/echo", "version": "1"},
                "network_class": "no-network",
                "privilege": "user",
                "timeout_seconds": 5,
                "output_cap_bytes": 1024,
            }
            with patch("backend.vortex_backend.subprocess.Popen") as mock_popen:
                rec = mgr._run_one(spec, "op-forged")
            mock_popen.assert_not_called()
            self.assertEqual(rec["status"], "unavailable")
            self.assertEqual(rec["termination_reason"], "adapter_disabled")
        finally:
            mgr.shutdown()

    def test_typed_schema_validation_allows_safe_and_rejects_hostile_args(self):
        # wpscan
        ok = host_adapters.validate_and_build_host_adapter(
            "wpscan", ["--url", "https://lab.example.test", "--enumerate", "vp,u", "--max-threads", "3", "--no-banner"]
        )
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["targets"], ["https://lab.example.test"])
        for bad in (
            ["--url", "ftp://lab.example.test"],
            ["--url", "https://user:pass@lab.example.test"],
            ["--url", "https://lab.example.test", "--output", "/tmp/out"],
            ["--url", "https://lab.example.test", "--proxy", "http://127.0.0.1:8080"],
            ["--url", "https://lab.example.test", "--disable-tls-checks"],
            ["--url", "https://lab.example.test", "--max-threads", "50"],
            ["--url", "https://lab.example.test", "--unknown-flag"],
            ["--no-banner"],
        ):
            self.assertFalse(host_adapters.validate_and_build_host_adapter("wpscan", bad)["ok"], bad)

        # httpx
        self.assertTrue(host_adapters.validate_and_build_host_adapter("httpx", ["-u", "https://lab.example.test", "-status-code", "-rate-limit", "5"])["ok"])
        self.assertFalse(host_adapters.validate_and_build_host_adapter("httpx", ["-l", "/tmp/targets.txt"])["ok"])
        self.assertFalse(host_adapters.validate_and_build_host_adapter("httpx", ["-u", "https://lab.example.test", "-follow-redirects"])["ok"])

        # subfinder & dnsrecon
        self.assertTrue(host_adapters.validate_and_build_host_adapter("subfinder", ["-d", "example.test", "-silent"])["ok"])
        self.assertFalse(host_adapters.validate_and_build_host_adapter("subfinder", ["-dL", "/tmp/d.txt"])["ok"])
        self.assertTrue(host_adapters.validate_and_build_host_adapter("dnsrecon", ["-d", "example.test", "-t", "std"])["ok"])
        self.assertFalse(host_adapters.validate_and_build_host_adapter("dnsrecon", ["-d", "example.test", "-t", "axfr"])["ok"])

        # lynis
        self.assertTrue(host_adapters.validate_and_build_host_adapter("lynis", ["audit", "system", "--quick"])["ok"])
        self.assertFalse(host_adapters.validate_and_build_host_adapter("lynis", ["audit", "system", "--upload"])["ok"])
        self.assertFalse(host_adapters.validate_and_build_host_adapter("lynis", ["update", "release"])["ok"])

        # File-scoped forensics adapters (regular file in cwd only; reject symlink/traversal/write flags).
        sample = self.cwd / "sample.bin"
        sample.write_bytes(b"hello world")
        link = self.cwd / "link.bin"
        link.symlink_to(sample)
        outside = self.cwd.parent / f"outside-{os.getpid()}.bin"
        outside.write_bytes(b"outside")
        try:
            self.assertTrue(host_adapters.validate_and_build_host_adapter("strings", ["-n", "6", "sample.bin"], cwd=self.cwd)["ok"])
            self.assertTrue(host_adapters.validate_and_build_host_adapter("exiftool", ["-json", "sample.bin"], cwd=self.cwd)["ok"])
            self.assertTrue(host_adapters.validate_and_build_host_adapter("objdump", ["-h", "sample.bin"], cwd=self.cwd)["ok"])
            self.assertFalse(host_adapters.validate_and_build_host_adapter("strings", ["link.bin"], cwd=self.cwd)["ok"])
            self.assertFalse(host_adapters.validate_and_build_host_adapter("strings", [str(outside)], cwd=self.cwd)["ok"])
            self.assertFalse(host_adapters.validate_and_build_host_adapter("exiftool", ["-overwrite_original", "sample.bin"], cwd=self.cwd)["ok"])
            self.assertFalse(host_adapters.validate_and_build_host_adapter("exiftool", ["-Title=evil", "sample.bin"], cwd=self.cwd)["ok"])
        finally:
            outside.unlink(missing_ok=True)

    def test_engagement_gate_catches_unknown_and_outbound_mutation(self):
        for net_class in ("unknown", "outbound-mutation", "outbound-read"):
            plan = {
                "commands": [{
                    "adapter_id": "custom.test.adapter",
                    "display": "custom target",
                    "network_class": net_class,
                    "risk": "high",
                    "privilege": "user",
                }],
                "scope": {},
            }
            self.assertTrue(plan_requires_engagement(plan), net_class)
            self.assertTrue(guardian.requires_engagement(plan), net_class)
            verdict = guardian.evaluate(plan, {"profile": "safe"}, None)
            self.assertTrue(verdict["blocked"], net_class)

        # Local OS apt mutation remains governed by root/preflight rather than engagement.
        apt_plan = {
            "commands": [{
                "adapter_id": "linux.packages.apt",
                "display": "apt-get update",
                "network_class": "outbound-mutation",
                "risk": "high",
                "privilege": "root-required",
            }],
            "scope": {},
        }
        self.assertFalse(plan_requires_engagement(apt_plan))
        self.assertFalse(guardian.requires_engagement(apt_plan))

    def test_cli_operator_direct_rejects_shell_syntax(self):
        from cli import vortex as cli
        from io import StringIO
        from contextlib import redirect_stderr
        err = StringIO()
        with redirect_stderr(err):
            rc = cli.main(["--dry-run", "run", "--", "echo", "a;b"])
        self.assertNotEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
