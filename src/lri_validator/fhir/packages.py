"""Locate, download and verify the pinned validator jar, IG packages and Java.

Everything lives under ``${XDG_CACHE_HOME:-~/.cache}/lri-validator/fhir/``:

- ``validator/<version>/validator_cli.jar``: the pinned HL7 validator.
- ``ig/<package>-<version>.tgz``: the pinned IG packages.
- ``home/.fhir/packages/``: the validator's package cache for IG dependencies.
  The validator is launched with ``-Duser.home=<cache>/home`` so it never
  reads or writes ``~/.fhir``.

Copying the whole directory to another machine pre-seeds it for air-gapped use.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from pathlib import Path


def _catalog() -> dict[str, object]:
    return json.loads(resources.files(__package__).joinpath("catalog.json").read_text(encoding="utf-8"))


CATALOG = _catalog()
VALIDATOR = CATALOG["validator"]
IG = CATALOG["ig"]
IG_VERSIONS: tuple[str, ...] = tuple(IG["versions"])
DEFAULT_IG_VERSION: str = IG["default_version"]
USER_AGENT = "lri-validator-fhir-fetch"


class EngineUnavailable(RuntimeError):
    """The FHIR validator cannot run. Never treated as a pass."""


@dataclass(frozen=True, slots=True)
class IgRelease:
    version: str
    label: str
    url: str
    sha256: str
    default_profile: str
    profiles: dict[str, str]
    coverage_notices: tuple[str, ...]

    @property
    def package_id(self) -> str:
        return IG["package_id"]

    @property
    def ruleset_version(self) -> str:
        return f"{self.package_id}#{self.version}"

    @property
    def filename(self) -> str:
        return f"{self.package_id}-{self.version}.tgz"


def ig_release(version: str | None = None) -> IgRelease:
    version = version or DEFAULT_IG_VERSION
    entry = IG["versions"].get(version)
    if entry is None:
        raise ValueError(f"Unsupported IG version {version!r}; choose one of {', '.join(IG_VERSIONS)}.")
    return IgRelease(
        version=version, label=entry["label"], url=entry["url"], sha256=entry["sha256"],
        default_profile=entry["default_profile"], profiles=dict(entry["profiles"]),
        coverage_notices=tuple(entry["coverage_notices"]),
    )


def cache_root() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "lri-validator" / "fhir"


@dataclass(frozen=True, slots=True)
class Layout:
    root: Path

    @property
    def jar(self) -> Path:
        return self.root / "validator" / VALIDATOR["version"] / "validator_cli.jar"

    @property
    def java_home(self) -> Path:
        """Value passed as ``-Duser.home`` so the package cache stays here."""
        return self.root / "home"

    def ig_package(self, release: IgRelease) -> Path:
        return self.root / "ig" / release.filename

    def require(self, release: IgRelease) -> None:
        missing = [path for path in (self.jar, self.ig_package(release)) if not path.is_file()]
        if missing:
            names = ", ".join(str(path) for path in missing)
            raise EngineUnavailable(f"FHIR validator files are missing ({names}). Run `sdc-validate fetch` first.")


def default_layout() -> Layout:
    return Layout(cache_root())


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


Opener = Callable[[str], object]


def _open(url: str) -> object:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=120)


def download(url: str, destination: Path, sha256: str, *, opener: Opener = _open) -> bool:
    """Download ``url`` to ``destination`` unless a verified copy exists.

    Returns ``True`` when a download happened. The file is written atomically and
    only kept when its SHA-256 matches.
    """
    if destination.is_file() and sha256_file(destination) == sha256:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".download-")
    try:
        with os.fdopen(handle, "wb") as output, opener(url) as response:  # type: ignore[attr-defined]
            shutil.copyfileobj(response, output, 1 << 20)
        actual = sha256_file(Path(temporary))
        if actual != sha256:
            raise EngineUnavailable(f"Checksum mismatch for {url}: expected {sha256}, received {actual}.")
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


_JAVA_VERSION = re.compile(r'version "(\d+)(?:\.(\d+))?')


def _java_major(output: str) -> int | None:
    match = _JAVA_VERSION.search(output)
    if not match:
        return None
    major = int(match.group(1))
    return int(match.group(2) or 0) if major == 1 else major


def find_java(env: dict[str, str] | None = None) -> str:
    """Return a usable ``java`` executable or raise :class:`EngineUnavailable`.

    ``JAVA_HOME`` wins over ``PATH``. The macOS ``/usr/bin/java`` stub exists even
    without a runtime, so the candidate must actually run.
    """
    env = dict(os.environ if env is None else env)
    minimum = int(VALIDATOR["minimum_java"])
    candidates: list[str] = []
    if env.get("JAVA_HOME"):
        candidates.append(str(Path(env["JAVA_HOME"]) / "bin" / "java"))
    on_path = shutil.which("java", path=env.get("PATH"))
    if on_path:
        candidates.append(on_path)
    problems: list[str] = []
    for candidate in dict.fromkeys(candidates):
        try:
            result = subprocess.run([candidate, "-version"], capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f"{candidate}: {exc}")
            continue
        major = _java_major(result.stderr + result.stdout)
        if result.returncode != 0 or major is None:
            problems.append(f"{candidate}: no Java runtime")
        elif major < minimum:
            problems.append(f"{candidate}: Java {major} is older than {minimum}")
        else:
            return candidate
    detail = f" ({'; '.join(problems)})" if problems else ""
    raise EngineUnavailable(
        f"Java {minimum} or later is required for FHIR validation and was not found{detail}. "
        "Install a Java runtime or set JAVA_HOME."
    )


def fetch(
    versions: tuple[str, ...] = IG_VERSIONS,
    *,
    layout: Layout | None = None,
    opener: Opener = _open,
    log: Callable[[str], None] = print,
) -> Layout:
    """Download and verify the jar and IG packages. Does not need Java."""
    layout = layout or default_layout()
    action = "Downloaded" if download(VALIDATOR["url"], layout.jar, VALIDATOR["sha256"], opener=opener) else "Verified"
    log(f"{action} validator {VALIDATOR['version']}: {layout.jar}")
    for version in versions:
        release = ig_release(version)
        path = layout.ig_package(release)
        action = "Downloaded" if download(release.url, path, release.sha256, opener=opener) else "Verified"
        log(f"{action} {release.ruleset_version}: {path}")
    return layout
