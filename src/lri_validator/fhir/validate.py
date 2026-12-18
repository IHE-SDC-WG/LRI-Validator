"""Validate FHIR resources against the HL7 Cancer Pathology Data Sharing IG."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from ..model import ValidationReport
from ..validator import UnsupportedInputError
from .engine import BatchEngine, Engine, EngineInput, InputFormat
from .outcome import map_outcome
from .packages import CATALOG, VALIDATOR, IgRelease, ig_release


_XML_ROOT = re.compile(r"<(?:[A-Za-z_][\w.-]*:)?([A-Za-z]+)[\s/>]")
_XML_PROFILE = re.compile(r"<(?:[A-Za-z_][\w.-]*:)?profile\s+value=\"([^\"]+)\"")
_XML_DECLARATION = re.compile(r"\A(?:<\?.*?\?>|<!--.*?-->|\s)*", re.DOTALL)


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
        body = stripped[_XML_DECLARATION.match(stripped).end():]
        root = _XML_ROOT.match(body)
        return FhirInput(text, "xml", root.group(1) if root else None, None, tuple(_XML_PROFILE.findall(body)))
    raise UnsupportedInputError("Input is neither FHIR JSON nor FHIR XML.")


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
