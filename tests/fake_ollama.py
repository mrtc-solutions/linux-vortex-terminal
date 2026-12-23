"""Scripted loopback Ollama for the MOCKED orchestrator tests. No inference."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

SSH_LOG = "sshd: Failed password for root from 203.0.113.9 port 40122 ssh2"


def findings(*items: dict[str, Any], **extra: Any) -> str:
    return json.dumps({"summary": "Repeated failed logins.", "findings": list(items), "assumptions": [], "missing_evidence": [],
                       "next_steps": ["show failed logins"], "confidence": 0.7, **extra})


def finding(title: str = "SSH brute force", severity: str = "high", category: str = "authentication", refs: tuple[str, ...] = ("E1",),
            quote: str = "Failed password for root from 203.0.113.9", explanation: str = "Repeated root login failures.") -> dict[str, Any]:
    return {"title": title, "category": category, "severity": severity, "confidence": 0.8, "evidence_refs": list(refs),
            "evidence_quote": quote, "explanation": explanation}


class FakeOllama:
    def __init__(self, models: dict[str, str]) -> None:
        self.models = dict(models)  # name -> digest
        self.loaded: dict[str, int] = {}
        self.replies: dict[str, Any] = {}
        self.chats: list[dict[str, Any]] = []
        self.active = self.max_active = 0
        self.max_loaded = 0
        self.delay = 0.0
        self.pulls: list[str] = []
        self.pull_records: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def send(self, value: Any, status: int = 200) -> None:
                raw = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def lines(self, records: list[dict[str, Any]]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                for record in records:
                    self.wfile.write(json.dumps(record).encode() + b"\n")
                    self.wfile.flush()

            def do_GET(self) -> None:
                if self.path == "/api/version":
                    return self.send({"version": "0.40.25-fake"})
                if self.path == "/api/tags":
                    return self.send({"models": [{"name": name, "digest": digest, "size": 400 * 1024 ** 2} for name, digest in fake.models.items()]})
                if self.path == "/api/ps":
                    return self.send({"models": [{"name": name, "size": 600 * 1024 ** 2, "context_length": context} for name, context in fake.loaded.items()]})
                return self.send({"error": "no"}, 404)

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                name = body.get("model")
                if self.path == "/api/pull":
                    fake.pulls.append(name)
                    self.lines(fake.pull_records)
                    if fake.pull_records and fake.pull_records[-1].get("status") == "success":
                        fake.models[name] = "digest-" + name
                    return None
                if name not in fake.models:
                    return self.send({"error": f"model '{name}' not found"}, 404)
                if self.path == "/api/show":
                    return self.send({"details": {"family": name.split(":")[0], "parameter_size": "0.5B"}, "capabilities": ["completion"],
                                      "model_info": {"general.architecture": "fake", "fake.context_length": 8192}})
                if self.path == "/api/generate":
                    if body.get("keep_alive") == 0:
                        fake.loaded.pop(name, None)
                    else:
                        fake.loaded[name] = 2048
                    return self.send({"model": name, "response": "", "done": True, "done_reason": "unload" if body.get("keep_alive") == 0 else "load"})
                with fake.lock:
                    fake.active += 1
                    fake.max_active = max(fake.max_active, fake.active)
                    fake.chats.append(body)
                    fake.loaded[name] = (body.get("options") or {}).get("num_ctx", 2048)
                    fake.max_loaded = max(fake.max_loaded, len(fake.loaded))
                try:
                    time.sleep(fake.delay)
                    reply = fake.replies.get(name, "ok")
                    if isinstance(reply, list):
                        reply = reply.pop(0) if len(reply) > 1 else reply[0]
                    if isinstance(reply, Callable):
                        reply = reply(body)
                    if isinstance(reply, int):
                        return self.send({"error": "model runner stopped"}, reply)
                    reason = "stop"
                    if isinstance(reply, tuple):
                        reply, reason = reply
                    self.lines([{"message": {"role": "assistant", "content": reply}, "done": False},
                                {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": reason,
                                 "eval_count": 20, "eval_duration": 10 ** 9, "prompt_eval_count": 50, "total_duration": 2 * 10 ** 9, "load_duration": 10 ** 8}])
                except OSError:
                    pass
                finally:
                    with fake.lock:
                        fake.active -= 1

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
