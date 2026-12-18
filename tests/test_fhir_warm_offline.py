"""Warm-engine and serve tests that need neither Java nor network access."""

from __future__ import annotations

import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from lri_validator import cli
from lri_validator.fhir import EngineInput, EngineUnavailable, ig_release
from lri_validator.fhir.engine import WarmEngine, WarmValidator, clear_state, state_path, write_state
from lri_validator.fhir.packages import Layout
from lri_validator import server as server_module
from lri_validator.server import ValidationHandler, ValidationServer
from tests.support import FHIR_VALID, ROOT, VALID, FhirFixtureEngine


FAKE_SERVER = """#!{python}
import json, sys, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
args = sys.argv[1:]
port = int(args[args.index("server") + 1])
nonce = args[args.index("-nonce") + 1]
with open({log!r}, "a") as log:
    log.write(json.dumps(args) + "\\n")

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("X-Validator-Nonce", nonce)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        self.reply(405, {{}})
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/stop":
            self.reply(200, {{}})
            raise SystemExit(0)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        self.reply(200, {{"resourceType": "OperationOutcome", "issue": [{{"severity": "warning", "code": "informational",
            "details": {{"text": query["profile"][0] + " " + self.headers["Content-Type"] + " " + str(len(body))}}}}]}})

HTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


@pytest.fixture()
def fake_validator(tmp_path: Path) -> tuple[Layout, str, Path]:
    layout = Layout(tmp_path / "cache")
    layout.jar.parent.mkdir(parents=True)
    layout.jar.write_bytes(b"jar")
    for version in ("1.0.1", "2.0.0"):
        package = layout.ig_package(ig_release(version))
        package.parent.mkdir(parents=True, exist_ok=True)
        package.write_bytes(b"tgz")
    log = tmp_path / "server.log"
    java = tmp_path / "java"
    java.write_text(FAKE_SERVER.format(python=sys.executable, log=str(log)))
    java.chmod(java.stat().st_mode | stat.S_IXUSR)
    return layout, str(java), log


def test_warm_validator_lifecycle(fake_validator) -> None:  # type: ignore[no-untyped-def]
    layout, java, log = fake_validator
    release = ig_release("1.0.1")
    with WarmValidator(release, layout=layout, java=java, startup_timeout=30) as validator:
        args = json.loads(log.read_text().splitlines()[0])
        assert args[args.index("server") + 1] == str(validator.port)
        assert args[args.index("-ig") + 1] == str(layout.ig_package(release))
        assert "-no-http-access" in args and args[args.index("-tx") + 1] == "n/a"
        engine = validator.engine()
        outcomes = engine.validate(
            [EngineInput("{}", "json", "http://p/a"), EngineInput("<x/>", "xml", "http://p/b")], release=release, tx=None,
        )
        assert [outcome["issue"][0]["details"]["text"] for outcome in outcomes] == [
            "http://p/a application/fhir+json 2", "http://p/b application/fhir+xml 4",
        ]
        process = validator.process
    assert process is not None and process.poll() is not None


def test_warm_engine_rejects_wrong_nonce(fake_validator) -> None:  # type: ignore[no-untyped-def]
    layout, java, _ = fake_validator
    release = ig_release("1.0.1")
    with WarmValidator(release, layout=layout, java=java, startup_timeout=30) as validator:
        impostor = WarmEngine(validator.url, "not-the-nonce", ig_version="1.0.1", tx=None)
        with pytest.raises(EngineUnavailable, match="not the warm FHIR validator"):
            impostor.validate([EngineInput("{}", "json", "http://p/a")], release=release, tx=None)


HANG_JAVA = """#!{python}
import os, sys, time
if sys.argv[1:] == ["-version"]:
    print('openjdk version "21.0.5" 2024-10-15', file=sys.stderr)
    sys.exit(0)
with open({pid_file!r}, "w") as handle:
    handle.write(str(os.getpid()))
if {hang!r}:
    time.sleep(600)
os.execv({python!r}, [{python!r}, {server!r}, *sys.argv[1:]])
"""


def _wrapper_java(directory: Path, *, hang: bool, server: Path | None = None) -> tuple[Path, Path]:
    """A fake ``java`` that answers ``-version``, records its pid, then hangs or runs ``server``."""
    directory.mkdir(parents=True, exist_ok=True)
    pid_file = directory / "pid"
    java = directory / "java"
    java.write_text(HANG_JAVA.format(python=sys.executable, pid_file=str(pid_file), hang=hang, server=str(server or "")))
    java.chmod(java.stat().st_mode | stat.S_IXUSR)
    return java, pid_file


def _wait_for(path: Path, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists() or not path.read_text():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)


def _assert_dead(pid: int, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() > deadline:
            os.kill(pid, signal.SIGKILL)
            raise AssertionError(f"validator process {pid} was left running")
        time.sleep(0.05)


def test_port_collision_leaves_other_validator_running(fake_validator, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    layout, java, _ = fake_validator
    release = ig_release("1.0.1")
    with WarmValidator(release, layout=layout, java=java, startup_timeout=30) as first:
        hanging, _ = _wrapper_java(tmp_path / "second", hang=True)
        second = WarmValidator(release, layout=layout, java=str(hanging), port=first.port, startup_timeout=30)
        children: list[subprocess.Popen[bytes] | None] = []
        stop = second.stop
        second.stop = lambda: (children.append(second.process), stop())  # type: ignore[method-assign]
        with pytest.raises(EngineUnavailable, match="different validator"):
            second.start()
        assert children and children[0] is not None and children[0].poll() is not None
        assert first.process is not None and first.process.poll() is None
        outcome = first.engine().validate([EngineInput("{}", "json", "http://p/a")], release=release, tx=None)
        assert outcome[0]["resourceType"] == "OperationOutcome"


@pytest.fixture()
def serve_env(tmp_path: Path) -> dict[str, str]:
    layout = Layout(tmp_path / "xdg" / "lri-validator" / "fhir")
    layout.jar.parent.mkdir(parents=True)
    layout.jar.write_bytes(b"jar")
    package = layout.ig_package(ig_release("1.0.1"))
    package.parent.mkdir(parents=True)
    package.write_bytes(b"tgz")
    return {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "xdg"), "JAVA_HOME": str(tmp_path / "jdk")}


def _serve(env: dict[str, str]) -> subprocess.Popen[str]:
    code = "import sys; from lri_validator.cli import sdc_main; raise SystemExit(sdc_main(['serve', '--port', '0']))"
    return subprocess.Popen(
        [sys.executable, "-c", code], cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def test_serve_sigterm_during_startup_stops_validator(serve_env: dict[str, str], tmp_path: Path) -> None:
    _, pid_file = _wrapper_java(tmp_path / "jdk" / "bin", hang=True)
    process = _serve(serve_env)
    try:
        _wait_for(pid_file)
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=30)
    finally:
        process.kill()
        if pid_file.exists():
            _assert_dead(int(pid_file.read_text()))
    assert process.returncode == 0, stderr
    assert "Traceback" not in stderr


def test_serve_sigterm_after_ready_cleans_up(serve_env: dict[str, str], tmp_path: Path) -> None:
    server_script = tmp_path / "fake_server.py"
    server_script.write_text(FAKE_SERVER.format(python=sys.executable, log=str(tmp_path / "server.log")))
    _, pid_file = _wrapper_java(tmp_path / "jdk" / "bin", hang=False, server=server_script)
    state = Path(serve_env["XDG_CACHE_HOME"]) / "lri-validator" / "fhir" / "warm.json"
    process = _serve(serve_env)
    try:
        assert process.stdout is not None
        for line in process.stdout:
            if line.startswith("Listening on"):
                break
        assert json.loads(state.read_text())["pid"] == int(pid_file.read_text())
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=30)
    finally:
        process.kill()
        if pid_file.exists():
            _assert_dead(int(pid_file.read_text()))
    assert process.returncode == 0, stderr
    assert "Traceback" not in stderr
    assert not state.exists()


def test_serve_stops_validator_when_state_write_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    events: list[str] = []

    class FakeValidator:
        def __init__(self, release, *, tx):  # type: ignore[no-untyped-def]
            self.release = release

        def start(self) -> None:
            events.append("start")

        def engine(self) -> FhirFixtureEngine:
            return FhirFixtureEngine()

        def stop(self) -> None:
            events.append("stop")

    def broken_write(_: object) -> None:
        raise PermissionError("cache is read-only")

    monkeypatch.setattr(cli, "WarmValidator", FakeValidator)
    monkeypatch.setattr(cli, "write_state", broken_write)
    monkeypatch.setattr(cli, "clear_state", lambda _: events.append("clear"))
    assert cli.sdc_main(["serve", "--port", "0"]) == 2
    assert events == ["start", "clear", "stop"]
    assert "cache is read-only" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGTERM) is not cli._interrupt


def test_warm_engine_rejects_mismatched_options() -> None:
    engine = WarmEngine("http://127.0.0.1:9", "n", ig_version="1.0.1", tx=None)
    with pytest.raises(EngineUnavailable, match="--ig-version"):
        engine.validate([], release=ig_release("2.0.0"), tx=None)
    with pytest.raises(EngineUnavailable, match="--tx"):
        engine.validate([], release=ig_release("1.0.1"), tx="https://tx.example.org/r4")


def test_unreachable_warm_engine_is_unavailable() -> None:
    engine = WarmEngine("http://127.0.0.1:9", "n", ig_version="1.0.1", tx=None, timeout=2)
    with pytest.raises(EngineUnavailable, match="not reachable"):
        engine.validate([EngineInput("{}", "json", "http://p/a")], release=ig_release("1.0.1"), tx=None)


def test_state_file_round_trip(fake_validator) -> None:  # type: ignore[no-untyped-def]
    layout, java, _ = fake_validator
    with WarmValidator(ig_release("2.0.0"), layout=layout, java=java, startup_timeout=30) as validator:
        write_state(validator)
        engine = WarmEngine.from_state(layout)
        assert (engine.url, engine.nonce, engine.ig_version) == (validator.url, validator.nonce, "2.0.0")
        clear_state(validator)
        assert not state_path(layout).exists()
    with pytest.raises(EngineUnavailable, match="sdc-validate serve"):
        WarmEngine.from_state(layout)


def test_startup_failure_is_unavailable(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    layout.jar.parent.mkdir(parents=True)
    layout.jar.write_bytes(b"jar")
    release = ig_release("1.0.1")
    layout.ig_package(release).parent.mkdir(parents=True)
    layout.ig_package(release).write_bytes(b"tgz")
    java = tmp_path / "java"
    java.write_text("#!/bin/sh\necho 'cannot load IG' \nexit 4\n")
    java.chmod(0o755)
    with pytest.raises(EngineUnavailable, match="status 4"):
        WarmValidator(release, layout=layout, java=str(java), startup_timeout=30).start()


def test_cli_warm_without_serve_exits_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert cli.sdc_main([str(FHIR_VALID / "1.0.1" / "exchange-bundle.json"), "--engine", "warm"]) == 2
    assert "sdc-validate serve" in capsys.readouterr().err


@pytest.fixture()
def endpoint():  # type: ignore[no-untyped-def]
    server = ValidationServer(0, engine=FhirFixtureEngine(), ig_version="1.0.1", tx=None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _post(url: str, body: bytes) -> tuple[int, dict[str, object]]:
    request = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_endpoint_validates_fhir_and_v2(endpoint: str) -> None:
    status, report = _post(endpoint + "/validate", (FHIR_VALID / "1.0.1" / "exchange-bundle.json").read_bytes())
    assert status == 200 and report["valid"] is True
    assert report["ruleset_version"] == "hl7.fhir.us.cancer-reporting#1.0.1"
    status, report = _post(endpoint + "/validate", (VALID / "cap-ecp.hl7").read_bytes())
    assert status == 200 and report["ruleset_version"] == "LRI-NAACCR-E6-2026-05-v2"


def test_endpoint_errors(endpoint: str) -> None:
    assert _post(endpoint + "/validate", b"BHS|^~\\&|batch\rMSH|^~\\&|m\r")[0] == 400
    assert _post(endpoint + "/validate", b"\xff\xfe\x00")[0] == 400
    assert _post(endpoint + "/other", b"{}")[0] == 404
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(endpoint + "/validate", timeout=30)
    assert error.value.code == 405


def test_endpoint_reports_engine_failure(endpoint: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object, **__: object) -> object:
        raise EngineUnavailable("validator stopped")

    monkeypatch.setattr(FhirFixtureEngine, "validate", broken)
    status, body = _post(endpoint + "/validate", b'{"resourceType": "Patient"}')
    assert status == 503 and "validator stopped" in body["error"]


def _raw(port: int, request: bytes, timeout: float = 10) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as connection:
        connection.sendall(request)
        chunks = []
        while chunk := connection.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)


def test_endpoint_rejects_negative_content_length(endpoint: str) -> None:
    port = int(endpoint.rsplit(":", 1)[1])
    response = _raw(port, b"POST /validate HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n{}")
    assert response.startswith(b"HTTP/1.0 400 ") or response.startswith(b"HTTP/1.1 400 ")
    assert b"must not be negative" in response


def test_stalled_client_does_not_block_others(endpoint: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ValidationHandler, "timeout", 1.0)
    port = int(endpoint.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=10) as stalled:
        stalled.sendall(b"POST /validate HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\nabc")
        started = time.monotonic()
        status, report = _post(endpoint + "/validate", (VALID / "cap-ecp.hl7").read_bytes())
        assert status == 200 and report["valid"] is True
        assert time.monotonic() - started < 1.0, "second request waited for the stalled one"
        assert stalled.recv(1) == b"", "stalled connection was not dropped"
