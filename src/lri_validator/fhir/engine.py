"""Backends that run the official HL7 FHIR Validator.

``BatchEngine`` launches ``validator_cli.jar`` once per call, validating every
input in that launch. ``WarmEngine`` sends each input over loopback HTTP to a
long-lived ``validator_cli.jar server`` process (:class:`WarmValidator`), so the
startup cost is paid once. Each backend returns one raw ``OperationOutcome`` per
input, in input order; mapping to findings happens in :mod:`.outcome`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from .outcome import EXT_FILE, extension_value
from .packages import CATALOG, VALIDATOR, EngineUnavailable, IgRelease, Layout, default_layout, find_java


InputFormat = Literal["json", "xml"]
FHIR_VERSION: str = CATALOG["fhir_version"]
PRIME_RESOURCE = '{"resourceType": "Patient", "id": "prime"}\n'


@dataclass(frozen=True, slots=True)
class EngineInput:
    content: str
    format: InputFormat
    profile: str


class Engine(Protocol):
    def validate(
        self, inputs: Sequence[EngineInput], *, release: IgRelease, tx: str | None,
    ) -> list[dict[str, object]]:
        """Return one ``OperationOutcome`` per input, in order."""


def engine_arguments(layout: Layout, release: IgRelease, tx: str | None, *, offline: bool) -> list[str]:
    """Validator options shared by the batch and warm backends."""
    arguments = ["-version", FHIR_VERSION, "-ig", str(layout.ig_package(release)), "-show-message-ids"]
    arguments += ["-tx", tx or "n/a"]
    if offline and not tx:
        arguments.append("-no-http-access")
    return arguments


def java_command(java: str, layout: Layout) -> list[str]:
    """Launch the jar with a fixed locale so finding messages do not follow the host's language."""
    return [
        java, f"-Duser.home={layout.java_home}", "-Djava.awt.headless=true",
        "-Duser.language=en", "-Duser.country=US", "-jar", str(layout.jar),
    ]


_STACK_FRAME = re.compile(r"^\s+(?:at \S|\.\.\. \d+ (?:more|common frames omitted))")


def _tail(text: str, lines: int = 15) -> str:
    """Return the last ``lines`` lines of output, without Java stack frames."""
    kept = [line for line in text.strip().splitlines() if not _STACK_FRAME.match(line)]
    return "\n".join(kept[-lines:])


class BatchEngine:
    """One ``java -jar validator_cli.jar`` launch per profile per call."""

    def __init__(
        self,
        layout: Layout | None = None,
        *,
        java: str | None = None,
        offline: bool = True,
        timeout: float = 900,
    ) -> None:
        self.layout = layout or default_layout()
        self.java = java
        self.offline = offline
        self.timeout = timeout

    def validate(
        self, inputs: Sequence[EngineInput], *, release: IgRelease, tx: str | None,
    ) -> list[dict[str, object]]:
        if not inputs:
            return []
        self.layout.require(release)
        java = self.java or find_java()
        results: list[dict[str, object] | None] = [None] * len(inputs)
        by_profile: dict[str, list[int]] = {}
        for index, item in enumerate(inputs):
            by_profile.setdefault(item.profile, []).append(index)
        for profile, indexes in by_profile.items():
            outcomes = self._run(java, [inputs[i] for i in indexes], profile, release, tx)
            for index, outcome in zip(indexes, outcomes):
                results[index] = outcome
        return [outcome for outcome in results if outcome is not None]

    def _run(
        self, java: str, inputs: Sequence[EngineInput], profile: str, release: IgRelease, tx: str | None,
    ) -> list[dict[str, object]]:
        with tempfile.TemporaryDirectory(prefix="sdc-fhir-") as directory:
            root = Path(directory)
            paths = []
            for number, item in enumerate(inputs, 1):
                path = root / f"input-{number:04d}.{item.format}"
                path.write_text(item.content, encoding="utf-8")
                paths.append(str(path))
            output = root / "outcome.json"
            command = [
                *java_command(java, self.layout),
                *engine_arguments(self.layout, release, tx, offline=self.offline),
                "-profile", profile, "-output", str(output), *paths,
            ]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=self.timeout, check=False)
            except subprocess.TimeoutExpired as exc:
                raise EngineUnavailable(f"The FHIR validator did not finish within {self.timeout:.0f} seconds.") from exc
            except OSError as exc:
                raise EngineUnavailable(f"The FHIR validator could not be launched: {exc}") from exc
            if not output.is_file():
                raise EngineUnavailable(
                    f"The FHIR validator exited with status {result.returncode} without a result. "
                    "If its dependency cache was never primed, run `sdc-validate fetch`.\n"
                    + _tail(result.stdout + "\n" + result.stderr)
                )
            try:
                data = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise EngineUnavailable(f"The FHIR validator wrote an unreadable result: {exc}") from exc
            return split_outcomes(data, paths)

    def prime(self, release: IgRelease) -> None:
        """Validate a trivial resource with network access so every dependency is cached."""
        engine = BatchEngine(self.layout, java=self.java, offline=False, timeout=self.timeout)
        engine.validate([EngineInput(PRIME_RESOURCE, "json", release.default_profile)], release=release, tx=None)


def split_outcomes(data: dict[str, object], paths: Sequence[str]) -> list[dict[str, object]]:
    """Return the ``OperationOutcome`` for each of ``paths`` from validator output."""
    if data.get("resourceType") == "OperationOutcome" and len(paths) == 1:
        return [data]
    if data.get("resourceType") != "Bundle":
        raise EngineUnavailable("The FHIR validator returned neither an OperationOutcome nor a Bundle.")
    by_file: dict[str, dict[str, object]] = {}
    for entry in data.get("entry", ()) or ():
        outcome = entry.get("resource") if isinstance(entry, dict) else None
        if isinstance(outcome, dict):
            name = extension_value(outcome, EXT_FILE)
            if isinstance(name, str):
                by_file[name] = outcome
                by_file.setdefault(Path(name).name, outcome)
    outcomes = []
    for path in paths:
        outcome = by_file.get(path) or by_file.get(Path(path).name)
        if outcome is None:
            raise EngineUnavailable(f"The FHIR validator returned no result for {Path(path).name}.")
        outcomes.append(outcome)
    return outcomes


NONCE_HEADER = "X-Validator-Nonce"
MEDIA_TYPES = {"json": "application/fhir+json", "xml": "application/fhir+xml"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _nonce_of(url: str, timeout: float) -> str | None:
    """Return the nonce a validator server echoes, or ``None`` when nothing answers."""
    request = urllib.request.Request(url + "/version", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.headers.get(NONCE_HEADER)
    except urllib.error.HTTPError as exc:
        return exc.headers.get(NONCE_HEADER)
    except (OSError, ValueError):
        return None


class WarmValidator:
    """A ``validator_cli.jar server`` process bound to loopback for one IG version.

    The process loads the IG once. Its output goes to ``<cache>/serve.log``.
    """

    def __init__(
        self,
        release: IgRelease,
        *,
        tx: str | None = None,
        layout: Layout | None = None,
        java: str | None = None,
        port: int | None = None,
        startup_timeout: float = 300,
    ) -> None:
        self.release = release
        self.tx = tx
        self.layout = layout or default_layout()
        self.java = java
        self.port = port
        self.startup_timeout = startup_timeout
        self.nonce = secrets.token_hex(16)
        self.process: subprocess.Popen[bytes] | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def log_path(self) -> Path:
        return self.layout.root / "serve.log"

    def start(self) -> "WarmValidator":
        self.layout.require(self.release)
        java = self.java or find_java()
        self.port = self.port or _free_port()
        command = [
            *java_command(java, self.layout), "server", str(self.port),
            *engine_arguments(self.layout, self.release, self.tx, offline=True),
            "-nonce", self.nonce,
        ]
        self.layout.root.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("wb") as log:
            try:
                self.process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            except OSError as exc:
                raise EngineUnavailable(f"The FHIR validator server could not be launched: {exc}") from exc
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                tail = _tail(self.log_path.read_text(encoding="utf-8", errors="replace"))
                raise EngineUnavailable(f"The FHIR validator server exited with status {self.process.returncode}.\n{tail}")
            nonce = _nonce_of(self.url, timeout=2)
            if nonce == self.nonce:
                return self
            if nonce is not None:
                self.stop()
                raise EngineUnavailable(f"Port {self.port} is answered by a different validator server.")
            time.sleep(0.25)
        self.stop()
        raise EngineUnavailable(f"The FHIR validator server did not start within {self.startup_timeout:.0f} seconds.")

    def stop(self) -> None:
        """Stop this instance's server process.

        ``/stop`` is sent only when the port echoes this instance's nonce, so a
        server owned by someone else is never shut down; otherwise only the
        child process is terminated.
        """
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        if self.port is not None and _nonce_of(self.url, timeout=2) == self.nonce:
            try:
                urllib.request.urlopen(urllib.request.Request(self.url + "/stop", data=b"", method="POST"), timeout=5).close()
                process.wait(timeout=15)
                return
            except (OSError, subprocess.TimeoutExpired):
                pass
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def engine(self) -> "WarmEngine":
        return WarmEngine(self.url, self.nonce, ig_version=self.release.version, tx=self.tx)

    def state(self) -> dict[str, object]:
        return {
            "url": self.url, "nonce": self.nonce, "ig_version": self.release.version, "tx": self.tx,
            "pid": self.process.pid if self.process else None, "validator_version": VALIDATOR["version"],
        }

    def __enter__(self) -> "WarmValidator":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()


class WarmEngine:
    """Validate over HTTP against a running :class:`WarmValidator`."""

    def __init__(self, url: str, nonce: str, *, ig_version: str, tx: str | None, timeout: float = 300) -> None:
        self.url = url.rstrip("/")
        self.nonce = nonce
        self.ig_version = ig_version
        self.tx = tx
        self.timeout = timeout

    @classmethod
    def from_state(cls, layout: Layout | None = None) -> "WarmEngine":
        """Connect to the validator started by ``sdc-validate serve``."""
        path = state_path(layout)
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise EngineUnavailable("No warm FHIR validator is running. Start one with `sdc-validate serve`.") from exc
        if state.get("validator_version") != VALIDATOR["version"]:
            raise EngineUnavailable("The running warm FHIR validator is a different version. Restart `sdc-validate serve`.")
        return cls(state["url"], state["nonce"], ig_version=state["ig_version"], tx=state.get("tx"))

    def validate(
        self, inputs: Sequence[EngineInput], *, release: IgRelease, tx: str | None,
    ) -> list[dict[str, object]]:
        if release.version != self.ig_version or (tx or None) != (self.tx or None):
            running = f"IG {self.ig_version}" + (f" with --tx {self.tx}" if self.tx else " without a terminology server")
            raise EngineUnavailable(
                f"The warm FHIR validator was started for {running}. "
                "Restart `sdc-validate serve` with matching --ig-version and --tx options."
            )
        return [self._post(item) for item in inputs]

    def _post(self, item: EngineInput) -> dict[str, object]:
        query = urllib.parse.urlencode({"profile": item.profile})
        request = urllib.request.Request(
            f"{self.url}/validateResource?{query}", data=item.content.encode("utf-8"), method="POST",
            headers={"Content-Type": MEDIA_TYPES[item.format], "Accept": "application/fhir+json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                nonce, body = response.headers.get(NONCE_HEADER), response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise EngineUnavailable(f"The warm FHIR validator returned HTTP {exc.code}: {detail}") from exc
        except OSError as exc:
            raise EngineUnavailable(f"The warm FHIR validator at {self.url} is not reachable: {exc}") from exc
        if nonce != self.nonce:
            raise EngineUnavailable(f"{self.url} is not the warm FHIR validator started by `sdc-validate serve`.")
        try:
            outcome = json.loads(body)
        except ValueError as exc:
            raise EngineUnavailable("The warm FHIR validator returned an unreadable result.") from exc
        if not isinstance(outcome, dict) or outcome.get("resourceType") != "OperationOutcome":
            raise EngineUnavailable("The warm FHIR validator did not return an OperationOutcome.")
        return outcome


def state_path(layout: Layout | None = None) -> Path:
    return (layout or default_layout()).root / "warm.json"


def write_state(validator: WarmValidator) -> Path:
    path = state_path(validator.layout)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".warm-")
    with os.fdopen(handle, "w", encoding="utf-8") as output:
        json.dump(validator.state(), output, indent=2)
    os.replace(temporary, path)
    return path


def clear_state(validator: WarmValidator) -> None:
    path = state_path(validator.layout)
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("nonce") == validator.nonce:
            path.unlink()
    except (OSError, ValueError):
        pass
