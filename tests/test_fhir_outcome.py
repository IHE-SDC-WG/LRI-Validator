from __future__ import annotations

import json

import pytest

from lri_validator.fhir.outcome import EXT_LINE, EXT_MESSAGE_ID, map_issue, map_outcome
from tests.support import FHIR_RECORDED


SECTION = "http://example.org/StructureDefinition/top|1.0.0"


def issue(severity: str, code: str = "structure", *, message_id: str | None = None, line: int | None = None, **extra: object) -> dict[str, object]:
    extensions = []
    if line is not None:
        extensions.append({"url": EXT_LINE, "valueInteger": line})
    if message_id is not None:
        extensions.append({"url": EXT_MESSAGE_ID, "valueCode": message_id})
    return {"severity": severity, "code": code, "extension": extensions, **extra}


@pytest.mark.parametrize(
    ("severity", "expected"),
    [("fatal", "error"), ("error", "error"), ("warning", "warning"), ("information", "information")],
)
def test_severity_mapping(severity: str, expected: str) -> None:
    assert map_issue(issue(severity), source_section=SECTION).severity == expected


def test_rule_id_prefers_message_id_then_issue_code() -> None:
    assert map_issue(issue("error", message_id="Validation_VAL_Profile_Minimum"), source_section=SECTION).rule_id == "Validation_VAL_Profile_Minimum"
    assert map_issue(issue("error", "invalid"), source_section=SECTION).rule_id == "invalid"


def test_location_line_message_and_source() -> None:
    finding = map_issue(
        issue("error", line=42, expression=["Bundle.entry[1].resource.status"], location=["Bundle.entry[1]"], details={"text": "Bad status"}),
        source_section=SECTION,
    )
    assert finding.location == "Bundle.entry[1].resource.status"
    assert finding.line_number == 42
    assert finding.message == "Bad status"
    assert finding.source_section == SECTION
    assert SECTION in finding.expected_behavior


def test_location_and_message_fallbacks() -> None:
    finding = map_issue(issue("warning", location=["Bundle.meta"], diagnostics="Diag"), source_section=SECTION)
    assert (finding.location, finding.line_number, finding.message) == ("Bundle.meta", None, "Diag")
    bare = map_issue({"severity": "error", "code": "processing"}, source_section=SECTION)
    assert bare.location == "(resource)"
    assert "processing" in bare.message


def test_map_outcome_suppresses_and_sorts() -> None:
    outcome = {
        "resourceType": "OperationOutcome",
        "issue": [
            issue("information", message_id="VALIDATION_VAL_PROFILE_SIGNPOST", line=1),
            issue("warning", message_id="B", line=9),
            issue("error", message_id="A", line=9),
            issue("error", message_id="C", line=2),
        ],
    }
    findings = map_outcome(outcome, source_section=SECTION, suppressed=["VALIDATION_VAL_PROFILE_SIGNPOST"])
    assert [finding.rule_id for finding in findings] == ["C", "A", "B"]


def test_map_outcome_rejects_other_resources() -> None:
    with pytest.raises(ValueError):
        map_outcome({"resourceType": "Bundle"}, source_section=SECTION)


def test_recorded_outcomes_use_known_extensions() -> None:
    index = json.loads((FHIR_RECORDED / "index.json").read_text(encoding="utf-8"))
    assert index["outcomes"]
    for filename in index["outcomes"].values():
        outcome = json.loads((FHIR_RECORDED / filename).read_text(encoding="utf-8"))
        findings = map_outcome(outcome, source_section=SECTION)
        assert all(finding.rule_id for finding in findings)
        assert any(finding.line_number for finding in findings)
