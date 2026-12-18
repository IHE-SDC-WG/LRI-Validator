"""Tests against the real HL7 FHIR Validator.

They need Java 17+ and `uv run sdc-validate fetch`. Locally they skip when either
is missing; CI sets SDC_REQUIRE_FHIR_ENGINE=1 so a missing engine fails instead.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import defaultdict

import pytest

from lri_validator.fhir import BatchEngine, EngineUnavailable, ig_release, validate_fhir_many
from lri_validator.fhir.packages import default_layout, find_java
from tests.support import (
    FHIR_CASES, FHIR_VALID, ROOT, FhirFixtureEngine, apply_fhir_case, fhir_ig_version, fhir_valid_fixtures, finding_key,
)


pytestmark = pytest.mark.fhir_engine


def _engine_problem() -> str | None:
    try:
        find_java()
        for version in ("1.0.1", "2.0.0"):
            default_layout().require(ig_release(version))
    except EngineUnavailable as exc:
        return str(exc)
    return None


@pytest.fixture(scope="module")
def engine() -> BatchEngine:
    problem = _engine_problem()
    if problem:
        if os.environ.get("SDC_REQUIRE_FHIR_ENGINE"):
            pytest.fail(problem)
        pytest.skip(problem)
    return BatchEngine()


@pytest.fixture(scope="module")
def live_reports(engine: BatchEngine) -> dict[str, object]:
    """Validate every fixture and case with one engine launch per IG version."""
    grouped: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for relative in fhir_valid_fixtures():
        grouped[fhir_ig_version(relative)].append((relative, (FHIR_VALID / relative).read_text(encoding="utf-8")))
    for case in FHIR_CASES:
        grouped[fhir_ig_version(case["base"])].append((case["name"], apply_fhir_case(case)))
    reports: dict[str, object] = {}
    for version, items in grouped.items():
        results = validate_fhir_many([text for _, text in items], ig_version=version, engine=engine)
        reports.update({name: report for (name, _), report in zip(items, results)})
    return reports


@pytest.mark.parametrize("relative", fhir_valid_fixtures())
def test_valid_fixture_passes_live(live_reports: dict[str, object], relative: str) -> None:
    report = live_reports[relative]
    assert report.valid, [finding for finding in report.findings if finding.severity == "error"]


@pytest.mark.parametrize("case", FHIR_CASES, ids=[case["name"] for case in FHIR_CASES])
def test_negative_case_fails_live(live_reports: dict[str, object], case: dict[str, object]) -> None:
    report = live_reports[case["name"]]
    errors = {finding.rule_id for finding in report.findings if finding.severity == "error"}
    assert set(case["expected"]) <= errors


def test_recordings_match_live_engine(live_reports: dict[str, object]) -> None:
    """Offline fixtures must stay in step with the pinned validator."""
    names = [*fhir_valid_fixtures(), *(case["name"] for case in FHIR_CASES)]
    texts = {relative: (FHIR_VALID / relative).read_text(encoding="utf-8") for relative in fhir_valid_fixtures()}
    texts.update({case["name"]: apply_fhir_case(case) for case in FHIR_CASES})
    versions = {relative: fhir_ig_version(relative) for relative in fhir_valid_fixtures()}
    versions.update({case["name"]: fhir_ig_version(case["base"]) for case in FHIR_CASES})
    for name in names:
        recorded = validate_fhir_many([texts[name]], ig_version=versions[name], engine=FhirFixtureEngine())[0]
        assert finding_key(recorded.to_dict()) == finding_key(live_reports[name].to_dict()), name


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    code = "import sys; from lri_validator.cli import sdc_main; raise SystemExit(sdc_main(sys.argv[1:]))"
    return subprocess.run([sys.executable, "-c", code, *args], cwd=ROOT, text=True, capture_output=True, check=False)


def test_cli_exit_codes_live(engine: BatchEngine, tmp_path) -> None:  # type: ignore[no-untyped-def]
    valid = _cli(str(FHIR_VALID / "2.0.0" / "pathology-bundle.json"), "--ig-version", "2.0.0", "--format", "json")
    assert valid.returncode == 0, valid.stderr
    assert json.loads(valid.stdout)["ruleset_version"] == "hl7.fhir.us.cancer-reporting#2.0.0"
    negative = tmp_path / "negative.json"
    negative.write_text(apply_fhir_case(next(case for case in FHIR_CASES if case["name"] == "missing-accession")))
    invalid = _cli(str(negative))
    assert invalid.returncode == 1, invalid.stderr
    assert "Validation_VAL_Profile_Minimum" in invalid.stdout


@pytest.fixture(scope="module", params=["1.0.1", "2.0.0"])
def warm(engine: BatchEngine, request: pytest.FixtureRequest):  # type: ignore[no-untyped-def]
    from lri_validator.fhir.engine import WarmValidator

    with WarmValidator(ig_release(request.param)) as validator:
        yield validator


def test_warm_engine_matches_batch_engine(warm, live_reports: dict[str, object]) -> None:  # type: ignore[no-untyped-def]
    version = warm.release.version
    names = [relative for relative in fhir_valid_fixtures() if fhir_ig_version(relative) == version]
    names += [case["name"] for case in FHIR_CASES if fhir_ig_version(case["base"]) == version]
    texts = {relative: (FHIR_VALID / relative).read_text(encoding="utf-8") for relative in fhir_valid_fixtures()}
    texts.update({case["name"]: apply_fhir_case(case) for case in FHIR_CASES})
    reports = validate_fhir_many([texts[name] for name in names], ig_version=version, engine=warm.engine())
    for name, report in zip(names, reports):
        assert report.to_dict() == live_reports[name].to_dict(), name


def test_warm_engine_second_request_skips_startup(warm) -> None:  # type: ignore[no-untyped-def]
    import time

    relative = next(relative for relative in fhir_valid_fixtures() if fhir_ig_version(relative) == warm.release.version)
    text = (FHIR_VALID / relative).read_text(encoding="utf-8")
    engine = warm.engine()
    validate_fhir_many([text], ig_version=warm.release.version, engine=engine)
    started = time.monotonic()
    validate_fhir_many([text], ig_version=warm.release.version, engine=engine)
    assert time.monotonic() - started < 5
