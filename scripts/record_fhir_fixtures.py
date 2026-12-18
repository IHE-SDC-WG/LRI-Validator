"""Re-record the OperationOutcome fixtures used by the offline FHIR tests.

Needs Java 17+ and a prior `uv run sdc-validate fetch`. Run from the repository root:

    uv run python scripts/record_fhir_fixtures.py
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lri_validator.fhir import BatchEngine, EngineInput, ig_release  # noqa: E402
from lri_validator.fhir.packages import VALIDATOR  # noqa: E402
from lri_validator.fhir.validate import inspect_input, select_profile  # noqa: E402
from tests.support import (  # noqa: E402
    FHIR_CASES, FHIR_RECORDED, FHIR_VALID, apply_fhir_case, fhir_ig_version, fhir_recording_key, fhir_valid_fixtures,
)


def inputs() -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for relative in fhir_valid_fixtures():
        grouped[fhir_ig_version(relative)].append((FHIR_VALID / relative).read_text(encoding="utf-8"))
    for case in FHIR_CASES:
        grouped[fhir_ig_version(case["base"])].append(apply_fhir_case(case))
    return grouped


def record() -> int:
    engine = BatchEngine()
    index: dict[str, str] = {}
    if FHIR_RECORDED.exists():
        shutil.rmtree(FHIR_RECORDED)
    FHIR_RECORDED.mkdir(parents=True)
    for version, texts in sorted(inputs().items()):
        release = ig_release(version)
        items = [inspect_input(text) for text in texts]
        engine_inputs = [EngineInput(item.text, item.format, select_profile(release, item.declared_profiles)) for item in items]
        outcomes = engine.validate(engine_inputs, release=release, tx=None)
        for engine_input, outcome in zip(engine_inputs, outcomes):
            key = fhir_recording_key(version, engine_input.profile, engine_input.content)
            filename = f"outcome-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:20]}.json"
            stable = {"resourceType": "OperationOutcome", "issue": outcome.get("issue", [])}
            (FHIR_RECORDED / filename).write_text(json.dumps(stable, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
            index[key] = filename
    document = {"validator_version": VALIDATOR["version"], "outcomes": dict(sorted(index.items()))}
    (FHIR_RECORDED / "index.json").write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Recorded {len(index)} OperationOutcomes in {FHIR_RECORDED}")
    return 0


if __name__ == "__main__":
    raise SystemExit(record())
