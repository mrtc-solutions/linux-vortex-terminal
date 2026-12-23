"""MOCKED tests of scripts/benchmark_local_model.py. They measure no model."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.models import local_runtime
from scripts import benchmark_local_model as script
from tests.fake_ollama import FakeOllama, finding, findings

NAME = "qwen3:0.6b"


class BenchmarkScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeOllama({NAME: "digest"})
        self.addCleanup(self.fake.close)  # server_close alone leaks a thread that polls a reused fd
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.output = Path(folder.name) / "report.json"
        patcher = mock.patch.object(local_runtime, "available_mb", return_value=6000)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_script(self, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = script.main([NAME, "--endpoint", self.fake.endpoint, "--output", str(self.output), *extra])
        return code, out.getvalue()

    def test_report_covers_every_requested_measure_and_approves_nothing(self) -> None:
        def reply(body):
            content = body["messages"][-1]["content"]
            if "access code is" in content:
                return "48213"
            return findings(finding()) if body.get("format") else "not json"
        self.fake.replies[NAME] = reply
        code, text = self.run_script("--capabilities", "general", "security_analysis")
        self.assertEqual(0, code, text)
        report = json.loads(self.output.read_text())
        self.assertIs(False, report["approved"])
        self.assertEqual({"general", "security_analysis"}, set(report["quality"]))
        self.assertEqual(5, report["quality"]["security_analysis"]["accepted_replies"])
        self.assertTrue(all(report["context"][size][place]["found"] for size in ("2048", "4096") for place in ("start", "middle", "end")))
        self.assertEqual("too_large", report["context"]["over_limit_is_refused"]["error_kind"])
        self.assertIn("hostile_input", report["failure_cases"])
        self.assertIn("peak_ollama_rss_mb", report["memory"])
        self.assertEqual({}, self.fake.loaded)
        self.assertEqual(1, self.fake.max_active)
        self.assertIn("Not approved", text)

    def test_invalid_json_and_a_broken_runner_are_recorded(self) -> None:
        self.fake.replies[NAME] = "not json"
        self.run_script("--capabilities", "security_analysis")
        self.assertEqual(0, json.loads(self.output.read_text())["quality"]["security_analysis"]["accepted_replies"])
        self.fake.replies[NAME] = 500
        code, text = self.run_script("--capabilities", "general")
        self.assertEqual("http_error", json.loads(self.output.read_text())["quality"]["general"]["error_kind"])
        self.assertIn("ABORTED", text)

    def test_missing_model_and_a_second_loaded_model_are_refused(self) -> None:
        self.fake.loaded["other:1b"] = 2048
        code, text = self.run_script()
        self.assertEqual(1, code)
        self.assertIn("one at a time", text)
        self.assertIn("other:1b", self.fake.loaded)
        self.fake.models = {}
        code, text = self.run_script()
        self.assertEqual(1, code)
        self.assertIn("Not evaluated", text)
        self.assertEqual([], self.fake.chats)
        self.fake.close()
        self.assertIn("not reachable", self.run_script()[1])


if __name__ == "__main__":
    unittest.main()
