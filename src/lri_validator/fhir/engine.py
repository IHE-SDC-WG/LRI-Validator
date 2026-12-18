"""Backends that run the official HL7 FHIR Validator.

``BatchEngine`` launches ``validator_cli.jar`` once per call, validating every
input in that launch. Each backend returns one raw ``OperationOutcome`` per input,
in input order; mapping to findings happens in :mod:`.outcome`.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from .outcome import EXT_FILE, extension_value
from .packages import CATALOG, EngineUnavailable, IgRelease, Layout, default_layout, find_java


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
