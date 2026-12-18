"""Map HL7 FHIR Validator ``OperationOutcome`` issues to :class:`Finding` values.

This module is pure: it reads a parsed ``OperationOutcome`` dictionary and
returns findings. It never launches the validator.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from ..model import Finding, Severity


EXT_BASE = "http://hl7.org/fhir/StructureDefinition/"
EXT_MESSAGE_ID = EXT_BASE + "operationoutcome-message-id"
EXT_LINE = EXT_BASE + "operationoutcome-issue-line"
EXT_COLUMN = EXT_BASE + "operationoutcome-issue-col"
EXT_FILE = EXT_BASE + "operationoutcome-file"

SEVERITY: dict[str, Severity] = {
    "fatal": "error",
    "error": "error",
    "warning": "warning",
    "information": "information",
}
_SEVERITY_ORDER = {"error": 0, "warning": 1, "information": 2}


def extension_value(element: Mapping[str, object], url: str) -> object | None:
    for extension in element.get("extension", ()) or ():
        if isinstance(extension, Mapping) and extension.get("url") == url:
            for key, value in extension.items():
                if key.startswith("value"):
                    return value
    return None


def _text(issue: Mapping[str, object]) -> str:
    details = issue.get("details")
    if isinstance(details, Mapping) and details.get("text"):
        return str(details["text"])
    if issue.get("diagnostics"):
        return str(issue["diagnostics"])
    return f"The validator reported a {issue.get('code', 'processing')} issue."


def _location(issue: Mapping[str, object]) -> str:
    for key in ("expression", "location"):
        values = issue.get(key)
        if isinstance(values, list) and values:
            return str(values[0])
    return "(resource)"


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def map_issue(issue: Mapping[str, object], *, source_section: str) -> Finding:
    """Map one ``OperationOutcome.issue`` to a :class:`Finding`."""
    severity = SEVERITY.get(str(issue.get("severity")), "error")
    message_id = extension_value(issue, EXT_MESSAGE_ID)
    rule_id = str(message_id) if message_id else str(issue.get("code") or "processing")
    return Finding(
        severity=severity,
        rule_id=rule_id,
        location=_location(issue),
        line_number=_int(extension_value(issue, EXT_LINE)),
        message=_text(issue),
        expected_behavior=f"Conform to {source_section} and the FHIR R4 base specification.",
        source_section=source_section,
    )


def map_outcome(
    outcome: Mapping[str, object],
    *,
    source_section: str,
    suppressed: Iterable[str] = (),
) -> tuple[Finding, ...]:
    """Map every issue in ``outcome``, dropping suppressed message ids.

    Findings are sorted by source position, then severity, so that the batch and
    warm engines produce the same order for the same input.
    """
    if outcome.get("resourceType") != "OperationOutcome":
        raise ValueError("The validator did not return an OperationOutcome.")
    skip = set(suppressed)
    ranked: list[tuple[tuple[object, ...], Finding]] = []
    for issue in outcome.get("issue", ()) or ():
        if not isinstance(issue, Mapping):
            continue
        if extension_value(issue, EXT_MESSAGE_ID) in skip:
            continue
        finding = map_issue(issue, source_section=source_section)
        column = _int(extension_value(issue, EXT_COLUMN)) or 0
        key = (
            finding.line_number or 0, column, _SEVERITY_ORDER[finding.severity],
            finding.rule_id, finding.location, finding.message,
        )
        ranked.append((key, finding))
    return tuple(finding for _, finding in sorted(ranked, key=lambda item: item[0]))
