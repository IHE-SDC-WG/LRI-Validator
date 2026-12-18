from __future__ import annotations

import pytest

from lri_validator import UnsupportedInputError, validate_message
from lri_validator.fhir import DEFAULT_IG_VERSION, ig_release, validate_fhir, validate_fhir_many
from lri_validator.fhir.validate import inspect_input, select_profile
from tests.support import (
    FHIR_CASES, FHIR_VALID, VALID, FhirFixtureEngine, apply_fhir_case, fhir_ig_version, fhir_valid_fixtures,
)


@pytest.mark.parametrize("relative", fhir_valid_fixtures())
def test_valid_fixtures_pass(relative: str) -> None:
    version = fhir_ig_version(relative)
    report = validate_fhir((FHIR_VALID / relative).read_text(encoding="utf-8"), ig_version=version, engine=FhirFixtureEngine())
    assert report.valid, [finding for finding in report.findings if finding.severity == "error"]
    assert report.ruleset_version == f"hl7.fhir.us.cancer-reporting#{version}"
    assert report.profile in ig_release(version).profiles
    assert not any(finding.rule_id.startswith("VALIDATION_VAL_PROFILE_SIGNPOST") for finding in report.findings)


@pytest.mark.parametrize("case", FHIR_CASES, ids=[case["name"] for case in FHIR_CASES])
def test_negative_cases_report_expected_errors(case: dict[str, object]) -> None:
    report = validate_fhir(apply_fhir_case(case), ig_version=fhir_ig_version(case["base"]), engine=FhirFixtureEngine())
    errors = {finding.rule_id for finding in report.findings if finding.severity == "error"}
    assert not report.valid
    assert set(case["expected"]) <= errors


def test_report_shape_matches_v2_report() -> None:
    fhir = validate_fhir((FHIR_VALID / "1.0.1" / "exchange-bundle.json").read_text(), engine=FhirFixtureEngine()).to_dict()
    v2 = validate_message((VALID / "cap-ecp.hl7").read_text()).to_dict()
    assert fhir.keys() == v2.keys()
    assert fhir["findings"][0].keys() == v2["findings"][0].keys()
    assert fhir["counts"].keys() == v2["counts"].keys()
    assert fhir["schema_version"] == v2["schema_version"]
    assert fhir["detected_report_style"] == "FHIR R4 JSON Bundle (transaction)"


def test_default_ig_version_is_stu1() -> None:
    assert DEFAULT_IG_VERSION == "1.0.1"
    report = validate_fhir((FHIR_VALID / "1.0.1" / "exchange-bundle.json").read_text(), engine=FhirFixtureEngine())
    assert report.ruleset_version.endswith("#1.0.1")


def test_offline_terminology_notice_and_tx_opt_in() -> None:
    text = (FHIR_VALID / "1.0.1" / "exchange-bundle.json").read_text()
    offline = validate_fhir(text, engine=FhirFixtureEngine())
    assert any("No terminology server was used" in notice for notice in offline.coverage_notices)

    class TxEngine(FhirFixtureEngine):
        def validate(self, inputs, *, release, tx):  # type: ignore[no-untyped-def]
            assert tx == "https://tx.example.org/r4"
            return super().validate(inputs, release=release, tx=None)

    online = validate_fhir(text, engine=TxEngine(), tx="https://tx.example.org/r4")
    assert any("https://tx.example.org/r4" in notice for notice in online.coverage_notices)
    assert not any("No terminology server was used" in notice for notice in online.coverage_notices)


def test_many_uses_one_engine_call() -> None:
    engine = FhirFixtureEngine()
    texts = [(FHIR_VALID / "1.0.1" / name).read_text() for name in ("exchange-bundle.json", "reporting-bundle.json")]
    reports = validate_fhir_many(texts, ig_version="1.0.1", engine=engine)
    assert len(engine.calls) == 1
    assert [report.profile.rsplit("/", 1)[1] for report in reports] == ["us-pathology-exchange-bundle", "us-pathology-reporting-bundle"]


def test_profile_selection_uses_declared_top_level_profile() -> None:
    release = ig_release("1.0.1")
    base = "http://hl7.org/fhir/us/cancer-reporting/StructureDefinition/"
    assert select_profile(release, []) == base + "us-pathology-exchange-bundle"
    assert select_profile(release, [base + "us-pathology-content-bundle|1.0.1"]) == base + "us-pathology-content-bundle"
    assert select_profile(release, [base + "us-pathology-bundle"]) == base + "us-pathology-exchange-bundle"
    assert select_profile(ig_release("2.0.0"), [base + "us-pathology-bundle"]) == base + "us-pathology-bundle"


def test_inspect_xml_input() -> None:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!-- synthetic -->\n'
        '<Bundle xmlns="http://hl7.org/fhir"><meta><profile value="http://example.org/p"/></meta></Bundle>'
    )
    item = inspect_input(xml)
    assert (item.format, item.resource_type, item.declared_profiles) == ("xml", "Bundle", ("http://example.org/p",))
    assert item.style == "FHIR R4 XML Bundle"


def test_inspect_malformed_json_still_goes_to_engine() -> None:
    item = inspect_input('{"resourceType": "Bundle" "type": ')
    assert (item.format, item.resource_type) == ("json", None)


def test_non_fhir_input_is_unsupported() -> None:
    with pytest.raises(UnsupportedInputError):
        validate_fhir("MSH|^~\\&|", engine=FhirFixtureEngine())


def test_unknown_ig_version() -> None:
    with pytest.raises(ValueError, match="Unsupported IG version"):
        validate_fhir("{}", ig_version="9.9.9", engine=FhirFixtureEngine())


CONTENT = "http://hl7.org/fhir/us/cancer-reporting/StructureDefinition/us-pathology-content-bundle"
REPORTING = "http://hl7.org/fhir/us/cancer-reporting/StructureDefinition/us-pathology-reporting-bundle"


def _xml_bundle(root_meta: str) -> str:
    return (
        f"<Bundle xmlns='http://hl7.org/fhir'><id value='b'/>{root_meta}<type value='collection'/>"
        f"<entry><resource><Bundle><meta><profile value='{CONTENT}'/></meta></Bundle></resource></entry></Bundle>"
    )


@pytest.mark.parametrize("meta", [
    f"<meta><profile value='{REPORTING}'/></meta>",
    f'<meta>\n  <profile   value = "{REPORTING}" />\n</meta>',
    f"<fhir:meta xmlns:fhir='http://hl7.org/fhir'><fhir:profile value='{REPORTING}'/></fhir:meta>",
])
def test_xml_profile_comes_from_root_meta_only(meta: str) -> None:
    item = inspect_input(_xml_bundle(meta))
    assert (item.resource_type, item.declared_profiles) == ("Bundle", (REPORTING,))
    assert select_profile(ig_release("1.0.1"), item.declared_profiles) == REPORTING


def test_xml_without_root_profile_matches_json_default() -> None:
    release = ig_release("1.0.1")
    xml = inspect_input(_xml_bundle(""))
    json_item = inspect_input(
        '{"resourceType": "Bundle", "type": "collection", "entry": [{"resource": '
        f'{{"resourceType": "Bundle", "meta": {{"profile": ["{CONTENT}"]}}}}}}]}}'
    )
    assert xml.declared_profiles == json_item.declared_profiles == ()
    assert select_profile(release, xml.declared_profiles) == select_profile(release, json_item.declared_profiles) == release.default_profile


def test_malformed_xml_still_goes_to_engine() -> None:
    item = inspect_input(f"<Bundle xmlns='http://hl7.org/fhir'><meta><profile value='{REPORTING}'>")
    assert (item.format, item.resource_type, item.declared_profiles) == ("xml", "Bundle", ())
    assert inspect_input("<not xml").declared_profiles == ()
