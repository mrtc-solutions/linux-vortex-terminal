"""ACTUAL inference tests. Skipped unless a real Ollama server is named.

    VORTEX_REAL_OLLAMA=http://127.0.0.1:11434 VORTEX_REAL_MODEL=<installed tag> \\
        python3 -m unittest -v tests.test_local_real_inference

The model is added to the registry for the test process only. Approvals here
are forced to exercise the pipeline; they say nothing about model quality.
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from backend import config
from backend.models import evidence as ev, local_benchmark, local_models, local_registry as registry, local_runtime, orchestrator
from backend.models.ollama_client import OllamaError
from backend.vortex_backend import Store

ENDPOINT, MODEL = os.environ.get("VORTEX_REAL_OLLAMA", ""), os.environ.get("VORTEX_REAL_MODEL", "")
SECOND = os.environ.get("VORTEX_REAL_MODEL_2", "")


@unittest.skipUnless(ENDPOINT and MODEL, "set VORTEX_REAL_OLLAMA and VORTEX_REAL_MODEL to run actual inference")
class RealInferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        entry = {"label": "test model", "purpose": "real inference test", "intended": ("general", "security_analysis"), "disk_gb": 0.1}
        extra = {name: entry for name in (MODEL, SECOND) if name and name not in local_models.LOCAL_MODELS}
        patcher = mock.patch.dict(local_models.LOCAL_MODELS, extra)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = Store(Path(self.tmp.name) / "vortex.db")
        self.settings = {**config.DEFAULTS, "ollama_endpoint": ENDPOINT, "local_ai_memory_reserve_mb": 256}

    def model(self, name: str = MODEL):
        return next(item for item in registry.snapshot(self.store, self.settings)["models"] if item["name"] == name)

    def force(self, name: str, capability: str) -> None:
        registry.save_benchmark(self.store, name, capability, self.model(name)["digest"], "forced-by-test", 5, 5, True, {}, [])
        registry.approve(self.store, self.settings, name, True)

    def test_discovery_load_and_unload(self) -> None:
        self.assertTrue(self.model()["available"])
        loaded = local_runtime.load(self.store, self.settings, MODEL)
        self.assertGreater(loaded["memory"]["measured_mb"], 0)
        self.assertTrue(self.model()["loaded"])
        self.assertFalse(local_runtime.unload(self.settings, MODEL)["loaded"])
        self.assertFalse(self.model()["loaded"])

    def test_fast_answer_with_real_metrics(self) -> None:
        self.force(MODEL, "general")
        run = orchestrator.orchestrate(self.store, self.settings, "What is the capital of France?", mode="fast")
        self.assertEqual("answered", run["state"], run["result"])
        self.assertIn("paris", run["result"]["answer"].lower())
        metrics = run["result"]["participants"][0]["metrics"]
        self.assertGreater(metrics["tokens_per_second"], 0)
        self.assertGreater(metrics["output_tokens"], 0)

    def test_structured_output_follows_the_schema(self) -> None:
        packet = ev.build_packet("Assess this log.", [{"content": "sshd: Failed password for root from 203.0.113.9"}], task_type="security_analysis")
        reply = local_runtime.infer(self.store, self.settings, self.model(), orchestrator._messages(packet, ev.ADVISORY_SCHEMA, None), schema=ev.ADVISORY_SCHEMA, max_tokens=700)
        checked = ev.validate_reply(reply["text"], packet, schema=ev.ADVISORY_SCHEMA)
        if reply["done_reason"] == "stop":
            self.assertFalse([item for item in checked["errors"] if "JSON" in item or "missing" in item], checked)

    def test_cancel_interrupts_generation(self) -> None:
        cancel = threading.Event()
        threading.Timer(1.0, cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(OllamaError) as caught:
            local_runtime.infer(self.store, self.settings, self.model(), [{"role": "user", "content": "Count from 1 to 5000, one number per line."}], max_tokens=1024, cancel=cancel)
        self.assertEqual("cancelled", caught.exception.kind)
        self.assertLess(time.monotonic() - started, 6)

    def test_benchmark_runs_and_never_approves(self) -> None:
        result = local_benchmark.run_benchmark(self.store, self.settings, MODEL, ["general"])
        self.assertEqual(5, result["results"]["general"]["total"])
        self.assertGreater(result["results"]["general"]["metrics"]["tokens_per_second"], 0)
        self.assertFalse(self.model()["approved"])
        print("\nreal benchmark:", result["results"])

    @unittest.skipUnless(SECOND, "set VORTEX_REAL_MODEL_2 for a real council")
    def test_council_ends_in_an_honest_state_with_one_loaded_model(self) -> None:
        self.force(MODEL, "security_analysis")
        self.force(SECOND, "security_analysis")
        self.settings["local_ai_max_output_tokens"] = 700
        self.settings["local_ai_context_tokens"] = 4096
        run = orchestrator.orchestrate(self.store, self.settings, "Assess this log for an attack", mode="council",
                                       evidence=[{"content": "sshd: Failed password for root from 203.0.113.9 port 4022 ssh2\n" * 4}])
        print("\nreal council:", run["state"], run["result"].get("message"), [item["message"] for item in run["timeline"]])
        self.assertIn(run["state"], {"answered", "review_incomplete", "failed"})
        self.assertLessEqual(len(registry.client_for(self.settings).ps()), 1)
        self.assertEqual("council", run["mode"])


if __name__ == "__main__":
    unittest.main()
