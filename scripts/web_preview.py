#!/usr/bin/env python3
"""Local simulation of the Vercel deployment (WEB_CLOUD runtime).

Serves the built single-file UI from dist/ and routes every /api/* request
through backend/webapi.py — the same router the Vercel Python function
uses. This is for development/verification of Web Mode without deploying:

    npm run build
    python3 scripts/web_preview.py --host 0.0.0.0 --port 3000

Cloud keys are read from the environment / .env exactly like production
(server-side only; never sent to the browser).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("VORTEX_RUNTIME", "WEB_CLOUD")
os.environ.setdefault("VORTEX_CONFIG_DIR", "/tmp/vortex-web-preview")

from webapi import MAX_BODY_BYTES, handle_request  # noqa: E402


def _security_headers(handler: BaseHTTPRequestHandler, *, html: bool = False) -> None:
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    handler.send_header("Cross-Origin-Opener-Policy", "same-origin")
    handler.send_header("Cross-Origin-Resource-Policy", "same-origin")
    handler.send_header("X-Vortex-Runtime", "WEB_CLOUD")
    if html:
        handler.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; connect-src 'self'; object-src 'none'; "
            "base-uri 'self'; frame-ancestors 'none'; form-action 'self'",
        )


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _api(self, method: str) -> None:
        body = b""
        if method == "POST":
            try:
                length = int(self.headers.get("content-length") or 0)
            except ValueError:
                length = 0
            if length > MAX_BODY_BYTES:
                data = json.dumps({"error": {"code": "payload_too_large", "message": "Request body exceeds maximum size."}}).encode("utf-8")
                self.send_response(413)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                _security_headers(self)
                self.end_headers()
                self.wfile.write(data)
                return
            if length > 0:
                body = self.rfile.read(length)
        client = self.client_address[0] if self.client_address else ""
        route_path = (self.path or "/").split("?", 1)[0]
        try:
            status, payload = handle_request(method, route_path, body, client)
        except Exception:
            status, payload = 500, {"error": {"code": "internal", "message": "The Vortex web preview hit an unexpected error."}}
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        _security_headers(self)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/"):
            return self._api("GET")
        index = ROOT / "dist" / "index.html"
        if not index.is_file():
            message = b"dist/index.html missing - run: npm run build"
            self.send_response(503)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(message)))
            _security_headers(self)
            self.end_headers()
            self.wfile.write(message)
            return
        data = index.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        _security_headers(self, html=True)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        if self.path.startswith("/api/"):
            return self._api("POST")
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[web-preview] %s\n" % (fmt % args))


def main() -> int:
    parser = argparse.ArgumentParser(description="Vortex Web Mode local preview")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3000)
    options = parser.parse_args()
    server = ThreadingHTTPServer((options.host, options.port), Handler)
    print(json.dumps({"web_preview": "online", "host": options.host,
                      "port": options.port, "runtime": "WEB_CLOUD"}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
