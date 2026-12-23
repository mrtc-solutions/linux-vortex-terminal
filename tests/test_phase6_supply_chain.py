"""Phase 6 security tests: supply-chain, installer shell-escaping, XML hardening, and report safety."""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from backend import artifacts, install_commands
from backend.reports import engine as reports_engine


class Phase6SupplyChainTests(unittest.TestCase):
    def test_install_commands_blocks_pipe_to_shell(self):
        for dangerous in (
            "curl -fsSL https://ollama.com/install.sh | sh",
            "curl -fsSL https://example.test/x | bash",
            "wget -qO- https://example.test/x | sudo sh",
            "wget -qO- https://example.test/x | env zsh",
        ):
            self.assertTrue(install_commands._paste_safe_line(dangerous).startswith("# "), dangerous)
        payload = install_commands.assemble({})["install_commands"]
        for line in payload["combined"].splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                self.assertNotIn("| sh", s)
                self.assertNotIn("| bash", s)

    def test_nmap_xml_blocks_utf16_dtd_pi_and_deep_nesting(self):
        src = {"kind": "generated_file", "path": "x.xml"}
        # UTF-16 BOM bypass attempt
        utf16_dtd = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><nmaprun/>'.encode("utf-16")
        self.assertEqual(artifacts.parse_nmap_xml(utf16_dtd, src)["state"], "tool_error")

        # Processing instruction (xml-stylesheet)
        pi_xml = b'<?xml version="1.0"?><?xml-stylesheet type="text/xsl" href="http://evil.test/x.xsl"?><nmaprun/>'
        self.assertEqual(artifacts.parse_nmap_xml(pi_xml, src)["state"], "tool_error")

        # Deep nesting bomb (>32 levels)
        deep_xml = b"<nmaprun>" + b"<a>" * 40 + b"</a>" * 40 + b"</nmaprun>"
        res = artifacts.parse_nmap_xml(deep_xml, src)
        self.assertEqual(res["state"], "tool_error")
        self.assertIn("depth", res["error"].lower())

        # Valid minimal nmap XML still parses cleanly
        valid_xml = b'<nmaprun scanner="nmap"><host><status state="up"/><address addr="192.0.2.10"/><ports><port protocol="tcp" portid="443"><state state="open"/><service name="https"/></port></ports></host></nmaprun>'
        ok = artifacts.parse_nmap_xml(valid_xml, src)
        self.assertEqual(ok["state"], "observed")
        self.assertEqual(len(ok["observations"]), 1)

    def test_reports_html_csp_and_pdf_control_char_sanitization(self):
        op = {
            "id": "op-1",
            "status": "succeeded",
            "commands": [{
                "display": "echo test",
                "status": "succeeded",
                "exit_code": 0,
                "stdout": "<script>alert(1)</script>\r\nline2) Tj BT /F1 99 Tf (pwn",
                "stderr": "",
            }],
        }
        html_doc = reports_engine.to_html(op)
        self.assertIn("Content-Security-Policy", html_doc)
        self.assertIn("default-src 'none'", html_doc)
        self.assertNotIn("<script>alert(1)</script>", html_doc)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_doc)

        escaped = reports_engine._pdf_escape("a\rb\nc\\d(e)f\x00g\x7fh")
        self.assertNotIn("\r", escaped)
        self.assertNotIn("\n", escaped)
        self.assertNotIn("\x00", escaped)
        self.assertNotIn("\x7f", escaped)
        self.assertEqual(escaped, "a b c\\\\d\\(e\\)f g h")

    def test_install_user_sh_escapes_special_paths_and_refuses_symlinks(self):
        repo_root = Path(__file__).resolve().parents[1]
        installer = repo_root / "scripts" / "install-user.sh"
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pwn_marker = base / "pwned"
            weird_root = base / f"repo'$(touch {pwn_marker})"
            (weird_root / "scripts").mkdir(parents=True)
            (weird_root / "cli").mkdir(parents=True)
            copied = weird_root / "scripts" / "install-user.sh"
            copied.write_bytes(installer.read_bytes())
            copied.chmod(0o755)
            stub_cli = weird_root / "cli" / "vortex.py"
            stub_cli.write_text("import sys; print('OK:' + ':'.join(sys.argv[1:]))\n", encoding="utf-8")

            bin_dir = base / "bin"
            res = subprocess.run(["bash", str(copied), str(bin_dir)], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)
            launcher = bin_dir / "vortex"
            self.assertTrue(launcher.is_file())
            self.assertEqual(stat.S_IMODE(launcher.stat().st_mode), 0o755)

            run_res = subprocess.run([str(launcher), "doctor"], capture_output=True, text=True, timeout=10)
            self.assertEqual(run_res.returncode, 0, run_res.stderr)
            self.assertEqual(run_res.stdout.strip(), "OK:doctor")
            self.assertFalse(pwn_marker.exists(), "command injection fired in install-user.sh wrapper!")

            # Symlink target must be refused.
            sym_dir = base / "symbin"
            sym_dir.mkdir()
            (sym_dir / "vortex").symlink_to(base / "victim")
            sym_res = subprocess.run(["bash", str(copied), str(sym_dir)], capture_output=True, text=True, timeout=10)
            self.assertNotEqual(sym_res.returncode, 0)
            self.assertIn("symlink", sym_res.stderr.lower())


if __name__ == "__main__":
    unittest.main()
