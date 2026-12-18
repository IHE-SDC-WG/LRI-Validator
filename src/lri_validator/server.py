"""Loopback HTTP endpoint for ``sdc-validate serve``.

``POST /validate`` takes one HL7 v2 message or FHIR resource as the request body
and returns the same JSON report as ``sdc-validate --format json``. FHIR inputs
go to a warm validator, so only the first start pays the engine's load time.
Each connection gets its own thread; FHIR requests share the one validator
through a lock, and a client that stalls is dropped after ``CLIENT_TIMEOUT``.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .fhir import EngineUnavailable, looks_like_fhir, validate_fhir
from .fhir.engine import Engine
from .validator import UnsupportedInputError, validate_message


MAX_BODY_BYTES = 50 * 1024 * 1024
CLIENT_TIMEOUT = 30.0


class ValidationServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, *, engine: Engine, ig_version: str, tx: str | None) -> None:
        super().__init__(("127.0.0.1", port), ValidationHandler)
        self.engine = engine
        self.ig_version = ig_version
        self.tx = tx
        self.lock = threading.Lock()

    def validate(self, text: str) -> dict[str, object]:
        if looks_like_fhir(text):
            with self.lock:
                report = validate_fhir(text, ig_version=self.ig_version, engine=self.engine, tx=self.tx)
        else:
            report = validate_message(text)
        return report.to_dict()


class ValidationHandler(BaseHTTPRequestHandler):
    server: ValidationServer
    server_version = "sdc-validate"
    sys_version = ""
    timeout = CLIENT_TIMEOUT

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        pass

    def _send(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path == "/validate":
            self._send(405, {"error": "Use POST /validate with the message or resource as the request body."})
        else:
            self._send(404, {"error": "Not found. Use POST /validate."})

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        if self.path != "/validate":
            self._send(404, {"error": "Not found. Use POST /validate."})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._send(411, {"error": "Content-Length is required."})
            return
        if length < 0:
            self._send(400, {"error": "Content-Length must not be negative."})
            return
        if length > MAX_BODY_BYTES:
            self._send(413, {"error": f"Request body exceeds {MAX_BODY_BYTES} bytes."})
            return
        try:
            body = self.rfile.read(length)
        except TimeoutError:
            self.close_connection = True
            return
        try:
            text = body.decode("utf-8-sig")
            self._send(200, self.server.validate(text))
        except (UnicodeError, UnsupportedInputError) as exc:
            self._send(400, {"error": str(exc)})
        except EngineUnavailable as exc:
            self._send(503, {"error": f"FHIR validation unavailable: {exc}"})
