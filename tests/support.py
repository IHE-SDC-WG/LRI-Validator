from __future__ import annotations

import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VALID = ROOT / "tests" / "fixtures" / "valid"
NEGATIVE = ROOT / "tests" / "fixtures" / "negative"
CONTENT_FIXTURES = ROOT / "tests" / "fixtures" / "content"
SEER_FIXTURES = ROOT / "tests" / "fixtures" / "seer"
CASES = json.loads((ROOT / "tests" / "fixtures" / "negative" / "cases.json").read_text())
CONTENT_CASES = json.loads((CONTENT_FIXTURES / "cases.json").read_text())


def apply_case(case: dict[str, object], *, base_dir: Path = VALID) -> str:
    value = (base_dir / case["base"]).read_text()
    for operation in case["operations"]:
        if operation["kind"] == "replace":
            assert operation["old"] in value
            value = value.replace(operation["old"], operation["new"], 1)
            continue
        lines = value.splitlines()
        matches = [index for index, line in enumerate(lines) if line.startswith(operation["segment"] + "|")]
        if operation["kind"] == "remove_segment":
            for index in reversed(matches):
                del lines[index]
            value = "\n".join(lines) + "\n"
            continue
        occurrence = int(operation.get("occurrence", 1))
        index = matches[occurrence - 1]
        parts = lines[index].split("|")
        field_number = int(operation["field"])
        part_index = field_number - 1 if operation["segment"] == "MSH" else field_number
        parts.extend([""] * max(0, part_index - len(parts) + 1))
        parts[part_index] = operation["value"]
        lines[index] = "|".join(parts)
        value = "\n".join(lines) + "\n"
    return value


def apply_content_case(name: str) -> str:
    case = next(case for case in CONTENT_CASES if case["name"] == name)
    return apply_case(case, base_dir=ROOT / "tests" / "fixtures")


def finding_key(report: dict[str, object]) -> list[tuple[str, str, str, int | None]]:
    return [(item["rule_id"], item["severity"], item["location"], item["line_number"]) for item in report["findings"]]


def seer_request_key(method: str, url: str, body: dict[str, object] | None) -> str:
    return json.dumps({"method": method, "url": url, "body": body}, sort_keys=True, separators=(",", ":"))


class FixtureTransport:
    def __init__(self) -> None:
        self.index = json.loads((SEER_FIXTURES / "index.json").read_text(encoding="utf-8"))
        self.calls: list[tuple[str, str, dict[str, object] | None]] = []

    def __call__(self, method: str, url: str, body: dict[str, object] | None) -> tuple[int, object]:
        self.calls.append((method, url, body))
        key = seer_request_key(method, url, body)
        if key not in self.index:
            raise AssertionError(f"Missing recorded SEER fixture for {key}")
        entry = self.index[key]
        data = json.loads((SEER_FIXTURES / entry["file"]).read_text(encoding="utf-8"))
        return int(entry["status"]), data


FHIR_FIXTURES = ROOT / "tests" / "fixtures" / "fhir"
FHIR_VALID = FHIR_FIXTURES / "valid"
FHIR_RECORDED = FHIR_FIXTURES / "recorded"
FHIR_CASES = json.loads((FHIR_FIXTURES / "negative" / "cases.json").read_text(encoding="utf-8"))


def fhir_ig_version(relative: str) -> str:
    return relative.split("/", 1)[0]


def fhir_valid_fixtures() -> list[str]:
    return sorted(path.relative_to(FHIR_VALID).as_posix() for path in FHIR_VALID.glob("*/*.*"))


def _pointer(path: str) -> list[str]:
    return [part.replace("~1", "/").replace("~0", "~") for part in path.lstrip("/").split("/")]


def _parent(document: object, path: str) -> tuple[object, str]:
    parts = _pointer(path)
    target = document
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    return target, parts[-1]


def _remove(document: object, path: str) -> object:
    parent, key = _parent(document, path)
    if isinstance(parent, list):
        return parent.pop(int(key))
    return parent.pop(key)


def _add(document: object, path: str, value: object) -> None:
    parent, key = _parent(document, path)
    if isinstance(parent, list):
        parent.append(value) if key == "-" else parent.insert(int(key), value)
    else:
        parent[key] = value


def apply_fhir_case(case: dict[str, object]) -> str:
    """Apply a JSON Patch subset (remove, replace, move) plus raw text edits."""
    text = (FHIR_VALID / case["base"]).read_text(encoding="utf-8")
    for operation in case["operations"]:
        if operation["op"] == "text":
            assert operation["old"] in text
            text = text.replace(operation["old"], operation["new"], 1)
            continue
        document = json.loads(text)
        if operation["op"] == "remove":
            _remove(document, operation["path"])
        elif operation["op"] == "replace":
            parent, key = _parent(document, operation["path"])
            assert (int(key) < len(parent)) if isinstance(parent, list) else key in parent
            parent[int(key) if isinstance(parent, list) else key] = operation["value"]
        elif operation["op"] == "move":
            _add(document, operation["path"], _remove(document, operation["from"]))
        else:
            raise ValueError(f"Unknown operation {operation['op']!r}")
        text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    return text


def fhir_case(name: str) -> dict[str, object]:
    return next(case for case in FHIR_CASES if case["name"] == name)


def fhir_recording_key(ig_version: str, profile: str, content: str) -> str:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return json.dumps({"ig": ig_version, "profile": profile, "sha256": digest}, sort_keys=True, separators=(",", ":"))


class FhirFixtureEngine:
    """Replays recorded validator output; fails loudly when a recording is missing."""

    def __init__(self) -> None:
        self.index = json.loads((FHIR_RECORDED / "index.json").read_text(encoding="utf-8"))["outcomes"]
        self.calls: list[list[object]] = []

    def validate(self, inputs, *, release, tx):  # type: ignore[no-untyped-def]
        self.calls.append(list(inputs))
        outcomes = []
        for item in inputs:
            key = fhir_recording_key(release.version, item.profile, item.content)
            if key not in self.index:
                raise AssertionError(f"Missing recorded FHIR outcome for {key}; run scripts/record_fhir_fixtures.py")
            outcomes.append(json.loads((FHIR_RECORDED / self.index[key]).read_text(encoding="utf-8")))
        return outcomes
