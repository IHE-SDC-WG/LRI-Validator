"""Engine plumbing tests that need neither Java nor network access."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from lri_validator.fhir import BatchEngine, EngineInput, EngineUnavailable, ig_release
from lri_validator.fhir.engine import split_outcomes
from lri_validator.fhir.outcome import EXT_FILE
from lri_validator.fhir.packages import VALIDATOR, Layout, download, fetch, find_java, sha256_file


FAKE_JAVA = """#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_JAVA_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if os.environ.get("FAKE_JAVA_FAIL"):
    print('Exception in thread "main" java.lang.Error: package hl7.terminology#5.0.0 not found', file=sys.stderr)
    for frame in range(20):
        print(f"\tat org.hl7.fhir.Loader.load{{frame}}(Loader.java:{{frame}})", file=sys.stderr)
    print("\t... 7 more", file=sys.stderr)
    sys.exit(3)
output = args[args.index("-output") + 1]
files = args[args.index("-output") + 2:]
entries = [{{"resource": {{"resourceType": "OperationOutcome",
    "extension": [{{"url": "{ext}", "valueString": name}}],
    "issue": [{{"severity": "error", "code": "invalid", "details": {{"text": os.path.basename(name)}}}}]}}}}
    for name in files]
data = entries[0]["resource"] if len(entries) == 1 else {{"resourceType": "Bundle", "entry": entries}}
with open(output, "w") as handle:
    json.dump(data, handle)
"""


@pytest.fixture()
def fake_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Layout, str, Path]:
    layout = Layout(tmp_path / "cache")
    layout.jar.parent.mkdir(parents=True)
    layout.jar.write_bytes(b"jar")
    for version in ("1.0.1", "2.0.0"):
        path = layout.ig_package(ig_release(version))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"tgz")
    java = tmp_path / "java"
    java.write_text(FAKE_JAVA.format(python=sys.executable, ext=EXT_FILE))
    java.chmod(java.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "java.log"
    monkeypatch.setenv("FAKE_JAVA_LOG", str(log))
    return layout, str(java), log


def test_batch_engine_one_launch_per_profile(fake_layout) -> None:  # type: ignore[no-untyped-def]
    layout, java, log = fake_layout
    release = ig_release("1.0.1")
    inputs = [
        EngineInput("{}", "json", "http://p/a"),
        EngineInput("<x/>", "xml", "http://p/b"),
        EngineInput("{}", "json", "http://p/a"),
    ]
    outcomes = BatchEngine(layout, java=java).validate(inputs, release=release, tx=None)
    assert [outcome["issue"][0]["details"]["text"] for outcome in outcomes] == ["input-0001.json", "input-0001.xml", "input-0002.json"]
    launches = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(launches) == 2
    first = launches[0]
    assert first[:4] == [
        f"-Duser.home={layout.java_home}", "-Djava.awt.headless=true", "-Duser.language=en", "-Duser.country=US",
    ]
    assert first[first.index("-jar") + 1] == str(layout.jar)
    assert first[first.index("-ig") + 1] == str(layout.ig_package(release))
    assert first[first.index("-version") + 1] == "4.0.1"
    assert first[first.index("-tx") + 1] == "n/a"
    assert "-no-http-access" in first
    assert first[first.index("-profile") + 1] == "http://p/a"


def test_batch_engine_tx_allows_network(fake_layout) -> None:  # type: ignore[no-untyped-def]
    layout, java, log = fake_layout
    BatchEngine(layout, java=java).validate([EngineInput("{}", "json", "http://p/a")], release=ig_release("2.0.0"), tx="https://tx.example.org/r4")
    args = json.loads(log.read_text().splitlines()[0])
    assert args[args.index("-tx") + 1] == "https://tx.example.org/r4"
    assert "-no-http-access" not in args


def test_batch_engine_failure_is_unavailable(fake_layout, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    layout, java, _ = fake_layout
    monkeypatch.setenv("FAKE_JAVA_FAIL", "1")
    with pytest.raises(EngineUnavailable, match="status 3") as error:
        BatchEngine(layout, java=java).validate([EngineInput("{}", "json", "http://p/a")], release=ig_release("1.0.1"), tx=None)
    message = str(error.value)
    assert "package hl7.terminology#5.0.0 not found" in message
    assert "sdc-validate fetch" in message
    assert "\tat " not in message and "more" not in message


def test_missing_jar_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(EngineUnavailable, match="sdc-validate fetch"):
        BatchEngine(Layout(tmp_path), java="java").validate([EngineInput("{}", "json", "http://p/a")], release=ig_release("1.0.1"), tx=None)


def test_split_outcomes_requires_every_input() -> None:
    bundle = {"resourceType": "Bundle", "entry": [{"resource": {"resourceType": "OperationOutcome", "extension": [{"url": EXT_FILE, "valueString": "/t/a.json"}]}}]}
    assert len(split_outcomes(bundle, ["/t/a.json"])) == 1
    with pytest.raises(EngineUnavailable):
        split_outcomes(bundle, ["/t/a.json", "/t/b.json"])


def test_find_java_rejects_missing_and_stub_runtimes(tmp_path: Path) -> None:
    stub = tmp_path / "bin" / "java"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\necho 'Unable to locate a Java Runtime.' >&2\nexit 1\n")
    stub.chmod(0o755)
    with pytest.raises(EngineUnavailable, match="Java 17 or later"):
        find_java({"PATH": str(stub.parent)})
    with pytest.raises(EngineUnavailable, match="Java 17 or later"):
        find_java({"PATH": str(tmp_path / "empty"), "JAVA_HOME": str(tmp_path / "nowhere")})


def test_find_java_checks_version(tmp_path: Path) -> None:
    home = tmp_path / "jdk"
    (home / "bin").mkdir(parents=True)
    java = home / "bin" / "java"
    java.write_text('#!/bin/sh\necho \'openjdk version "11.0.2" 2019-01-15\' >&2\n')
    java.chmod(0o755)
    with pytest.raises(EngineUnavailable, match="older than 17"):
        find_java({"JAVA_HOME": str(home), "PATH": ""})
    java.write_text('#!/bin/sh\necho \'openjdk version "21.0.5" 2024-10-15 LTS\' >&2\n')
    assert find_java({"JAVA_HOME": str(home), "PATH": ""}) == str(java)


class FakeResponse(io.BytesIO):
    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def test_download_verifies_checksum(tmp_path: Path) -> None:
    import hashlib

    payload = b"package bytes"
    digest = hashlib.sha256(payload).hexdigest()
    calls: list[str] = []

    def opener(url: str) -> FakeResponse:
        calls.append(url)
        return FakeResponse(payload)

    target = tmp_path / "a" / "pkg.tgz"
    assert download("https://example.org/pkg", target, digest, opener=opener) is True
    assert sha256_file(target) == digest
    assert download("https://example.org/pkg", target, digest, opener=opener) is False
    assert len(calls) == 1
    with pytest.raises(EngineUnavailable, match="Checksum mismatch"):
        download("https://example.org/other", tmp_path / "b.tgz", "0" * 64, opener=opener)
    assert not (tmp_path / "b.tgz").exists()
    assert [name for name in os.listdir(tmp_path) if name.startswith(".download-")] == []


def test_fetch_downloads_pinned_urls(tmp_path: Path) -> None:
    requested: list[str] = []

    def opener(url: str) -> FakeResponse:
        requested.append(url)
        return FakeResponse(b"x")

    with pytest.raises(EngineUnavailable, match="Checksum mismatch"):
        fetch(("1.0.1",), layout=Layout(tmp_path), opener=opener, log=lambda _: None)
    assert requested == [VALIDATOR["url"]]
