"""Validate FHIR resources against the HL7 Cancer Pathology Data Sharing IG."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ElementTree
from collections.abc import Sequence
from dataclasses import dataclass

from ..model import ValidationReport
from ..validator import UnsupportedInputError
from .engine import BatchEngine, Engine, EngineInput, InputFormat
from .outcome import map_outcome
from .packages import CATALOG, VALIDATOR, IgRelease, ig_release


_XML_CHUNK = 64 * 1024


@dataclass(frozen=True, slots=True)
class FhirInput:
    text: str
    format: InputFormat
    resource_type: str | None
    bundle_type: str | None
    declared_profiles: tuple[str, ...]

    @property
    def style(self) -> str:
        kind = self.resource_type or "resource"
        suffix = f" ({self.bundle_type})" if self.bundle_type else ""
        return f"FHIR R4 {self.format.upper()} {kind}{suffix}"


def looks_like_fhir(text: str) -> bool:
    return text.lstrip("\ufeff \t\r\n").startswith(("{", "<"))


def inspect_input(text: str) -> FhirInput:
    """Detect the format and declared profiles without validating anything."""
    text = text.lstrip("\ufeff")
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return FhirInput(text, "json", None, None, ())
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        profiles = meta.get("profile") if isinstance(meta.get("profile"), list) else []
        resource_type = data.get("resourceType") if isinstance(data.get("resourceType"), str) else None
        bundle_type = data.get("type") if resource_type == "Bundle" and isinstance(data.get("type"), str) else None
        return FhirInput(text, "json", resource_type, bundle_type, tuple(str(p) for p in profiles))
    if stripped.startswith("<"):
        resource_type, profiles = _inspect_xml(stripped)
        return FhirInput(text, "xml", resource_type, None, profiles)
    raise UnsupportedInputError("Input is neither FHIR JSON nor FHIR XML.")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _inspect_xml(text: str) -> tuple[str | None, tuple[str, ...]]:
    """Return the root element name and the root resource's own ``meta.profile`` values.

    Parses only as far as the root's ``meta``; profiles of nested resources are
    never read. Malformed XML yields no profiles, like malformed JSON.
    """
    parser = ElementTree.XMLPullParser(events=("start", "end"))
    root: str | None = None
    profiles: list[str] = []
    depth = 0
    in_meta = False
    try:
        for offset in range(0, len(text), _XML_CHUNK):
            parser.feed(text[offset:offset + _XML_CHUNK])
            for event, element in parser.read_events():
                name = _local_name(element.tag)
                if event == "end":
                    depth -= 1
                    if in_meta and depth == 1:
                        return root, tuple(profiles)
                    continue
                depth += 1
                if depth == 1:
                    root = name
                elif depth == 2:
                    if name == "meta":
                        in_meta = True
                    elif name != "id":
                        return root, ()
                elif depth == 3 and in_meta and name == "profile" and element.get("value"):
                    profiles.append(element.get("value", ""))
        parser.close()
    except ElementTree.ParseError:
        return root, ()
    return root, ()


def select_profile(release: IgRelease, declared: Sequence[str]) -> str:
    """Use a top-level IG profile declared in ``meta.profile``, else the default."""
    for profile in declared:
        canonical = profile.split("|", 1)[0]
        if canonical in release.profiles:
            return canonical
    return release.default_profile


def coverage_notices(release: IgRelease, tx: str | None) -> tuple[str, ...]:
    templates = CATALOG["coverage_notices"]
    values = {
        "validator_name": VALIDATOR["name"], "validator_version": VALIDATOR["version"],
        "package_id": release.package_id, "ig_version": release.version, "tx": tx or "",
    }
    notices = [templates["engine"].format(**values)]
    notices.append(templates["terminology_online" if tx else "terminology_offline"].format(**values))
    notices.append(templates["references"])
    notices.extend(release.coverage_notices)
    return tuple(notices)


def build_report(
    outcome: dict[str, object], *, item: FhirInput, profile: str, release: IgRelease, tx: str | None,
) -> ValidationReport:
    findings = map_outcome(outcome, source_section=f"{profile}|{release.version}", suppressed=CATALOG["suppressed_message_ids"])
    counts = {severity: sum(finding.severity == severity for finding in findings) for severity in ("error", "warning", "information")}
    return ValidationReport(
        schema_version=CATALOG["schema_version"],
        ruleset_version=release.ruleset_version,
        profile=profile,
        detected_report_style=item.style,
        valid=counts["error"] == 0,
        counts=counts,
        findings=findings,
        coverage_notices=coverage_notices(release, tx),
    )


def validate_fhir_many(
    texts: Sequence[str],
    *,
    ig_version: str | None = None,
    engine: Engine | None = None,
    tx: str | None = None,
) -> list[ValidationReport]:
    """Validate several inputs with a single engine call.

    Raises :class:`UnsupportedInputError` for non-FHIR text and
    :class:`~lri_validator.fhir.packages.EngineUnavailable` when the engine cannot run.
    """
    release = ig_release(ig_version)
    items = [inspect_input(text) for text in texts]
    profiles = [select_profile(release, item.declared_profiles) for item in items]
    engine = engine or BatchEngine()
    outcomes = engine.validate(
        [EngineInput(item.text, item.format, profile) for item, profile in zip(items, profiles)],
        release=release, tx=tx,
    )
    return [
        build_report(outcome, item=item, profile=profile, release=release, tx=tx)
        for outcome, item, profile in zip(outcomes, items, profiles)
    ]


def validate_fhir(
    text: str,
    *,
    ig_version: str | None = None,
    engine: Engine | None = None,
    tx: str | None = None,
) -> ValidationReport:
    """Validate one FHIR JSON or XML resource and return a :class:`ValidationReport`."""
    return validate_fhir_many([text], ig_version=ig_version, engine=engine, tx=tx)[0]
