from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lri_validator import cli
from lri_validator.fhir import validate as fhir_validate
from tests.support import CASES, FHIR_CASES, FHIR_VALID, ROOT, VALID, FhirFixtureEngine, apply_case, apply_fhir_case


def run(module_main: str, *args: str, env: dict[str, str] | None = None, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    code = f"import sys; from lri_validator.cli import {module_main}; raise SystemExit({module_main}(sys.argv[1:]))"
    return subprocess.run(
        [sys.executable, "-c", code, *args], cwd=ROOT, input=stdin, text=True, capture_output=True, check=False,
        env={**os.environ, **(env or {})},
    )


@pytest.fixture()
def fixture_engine(monkeypatch: pytest.MonkeyPatch) -> FhirFixtureEngine:
    engine = FhirFixtureEngine()
    monkeypatch.setattr(fhir_validate, "BatchEngine", lambda: engine)
    return engine


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_v2_output_identical_to_lri_validate(fmt: str) -> None:
    path = str(VALID / "cap-ecp.hl7")
    expected = run("main", path, "--format", fmt)
    actual = run("sdc_main", path, "--format", fmt)
    assert (actual.returncode, actual.stdout, actual.stderr) == (expected.returncode, expected.stdout, expected.stderr)


def test_v2_errors_and_stdin(tmp_path: Path) -> None:
    path = tmp_path / "invalid.hl7"
    path.write_text(apply_case(next(case for case in CASES if case["name"] == "wrong-version")))
    assert run("sdc_main", str(path)).returncode == 1
    result = run("sdc_main", "-", stdin=(VALID / "unstructured-narrative.hl7").read_text())
    assert result.returncode == 0 and "NAACCR LRI: PASS" in result.stdout


def test_missing_engine_exits_two(tmp_path: Path) -> None:
    result = run("sdc_main", str(FHIR_VALID / "1.0.1" / "exchange-bundle.json"), env={"XDG_CACHE_HOME": str(tmp_path)})
    assert result.returncode == 2
    assert "sdc-validate fetch" in result.stderr
    assert "PASS" not in result.stdout


def test_unreadable_and_unsupported_inputs_exit_two(tmp_path: Path) -> None:
    batch = tmp_path / "batch.hl7"
    batch.write_text("BHS|^~\\&|batch\rMSH|^~\\&|message\r")
    assert run("sdc_main", str(batch)).returncode == 2
    assert run("sdc_main", str(tmp_path / "missing.json")).returncode == 2


def test_fhir_pass_and_fail_exit_codes(fixture_engine: FhirFixtureEngine, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.sdc_main([str(FHIR_VALID / "1.0.1" / "exchange-bundle.json")]) == 0
    out = capsys.readouterr().out
    assert out.startswith("FHIR hl7.fhir.us.cancer-reporting#1.0.1: PASS\n")
    assert "Profile: http://hl7.org/fhir/us/cancer-reporting/StructureDefinition/us-pathology-exchange-bundle" in out

    case = next(case for case in FHIR_CASES if case["name"] == "missing-presented-form")
    path = tmp_path / "negative.json"
    path.write_text(apply_fhir_case(case))
    assert cli.sdc_main([str(path), "--ig-version", "2.0.0", "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ruleset_version"] == "hl7.fhir.us.cancer-reporting#2.0.0"
    assert report["valid"] is False


def test_directory_and_mixed_formats(fixture_engine: FhirFixtureEngine, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "a.json").write_text((FHIR_VALID / "1.0.1" / "exchange-bundle.json").read_text())
    (tmp_path / "b.json").write_text((FHIR_VALID / "1.0.1" / "reporting-bundle.json").read_text())
    (tmp_path / "c.hl7").write_text((VALID / "cap-ecp.hl7").read_text())
    (tmp_path / "ignored.md").write_text("not a message")
    assert cli.sdc_main([str(tmp_path), "--format", "json"]) == 0
    results = json.loads(capsys.readouterr().out)["results"]
    assert [Path(item["path"]).name for item in results] == ["a.json", "b.json", "c.hl7"]
    assert [item["report"]["ruleset_version"].split("#")[0] for item in results] == [
        "hl7.fhir.us.cancer-reporting", "hl7.fhir.us.cancer-reporting", "LRI-NAACCR-E6-2026-05-v2",
    ]
    assert len(fixture_engine.calls) == 1, "FHIR inputs share one engine call"

    assert cli.sdc_main([str(tmp_path)]) == 0
    text = capsys.readouterr().out
    assert f"== {tmp_path / 'c.hl7'}\nNAACCR LRI: PASS" in text


def test_one_file_directory_keeps_multi_shape(fixture_engine: FhirFixtureEngine, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "a.json").write_text((FHIR_VALID / "1.0.1" / "exchange-bundle.json").read_text())
    assert cli.sdc_main([str(tmp_path), "--format", "json"]) == 0
    results = json.loads(capsys.readouterr().out)["results"]
    assert [Path(item["path"]).name for item in results] == ["a.json"]
    assert cli.sdc_main([str(tmp_path)]) == 0
    assert capsys.readouterr().out.startswith(f"== {tmp_path / 'a.json'}\n")


def test_fetch_checks_java_before_downloading(tmp_path: Path) -> None:
    result = run("sdc_main", "fetch", env={"XDG_CACHE_HOME": str(tmp_path), "PATH": str(tmp_path / "empty"), "JAVA_HOME": ""})
    assert result.returncode == 2
    assert "Java 17 or later" in result.stderr
    assert "Downloaded" not in result.stdout
    assert list(tmp_path.iterdir()) == []


def test_unreadable_file_reported_in_multi_json(fixture_engine: FhirFixtureEngine, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = FHIR_VALID / "1.0.1" / "exchange-bundle.json"
    assert cli.sdc_main([str(good), str(tmp_path / "missing.json"), "--format", "json"]) == 2
    captured = capsys.readouterr()
    results = json.loads(captured.out)["results"]
    assert "report" in results[0] and "error" in results[1]
    assert "missing.json" in captured.err


def test_lri_validate_has_no_fhir_options() -> None:
    result = run("main", "--help")
    assert "--ig-version" not in result.stdout and "--engine" not in result.stdout
