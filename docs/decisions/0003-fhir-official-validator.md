# 0003: Validate FHIR with the official HL7 validator

Status: accepted

## Context

Contract B (AG 1.3, SDC Message Validator) needs pass/fail verdicts against the HL7 Cancer Pathology Data Sharing IG (`hl7.fhir.us.cancer-reporting`, FHIR R4) alongside the existing HL7 v2 LRI checks. Vendors will compare our verdicts with what other tools report, so the verdicts must match the reference implementation.

Alternatives considered:

1. **Hand-written Python rules**, mirroring the v2 approach. FHIR conformance includes profile slicing, invariants written in FHIRPath, US Core inheritance and terminology bindings. Re-implementing those would drift from the reference engine and would need re-work for each IG version.
2. **A Python FHIR library** (for example `fhir.resources`). These check base-resource structure but not IG profiles, slicing or invariants.
3. **The HL7 Java validator (`validator_cli.jar`)**. This is the reference engine the IG publisher and Connectathons use. It needs Java 17+ and about 10–15 s to load packages on a cold start.
4. **A hosted validator** (validator.fhir.org). Sends clinical content to a third party and depends on its availability.

## Decision

Wrap the official validator, pinned by version and SHA-256 in `src/lri_validator/fhir/catalog.json`, and map its `OperationOutcome` into the existing `Finding` / `ValidationReport` model. The single-file HTML page does not gain FHIR support.

- IG `1.0.1` (STU 1) is the default. `2.0.0` (STU 2) can be selected with `--ig-version 2.0.0`.
- Validation runs offline: `-tx n/a -no-http-access`. `--tx <url>` opts in to a terminology server, as `--content` opts in to SEER.
- A missing Java runtime, jar or package cache exits `2`. It is never reported as a pass.
- The validator runs with `-Duser.home=<cache>/home` so its package cache lives under `${XDG_CACHE_HOME:-~/.cache}/lri-validator/fhir/` and never touches `~/.fhir`.

## Spike findings (validator 7.0.10, December 2026)

Verified by running the pinned jar:

- **Options:** `-version 4.0.1`, `-ig <package.tgz>` (a local, checksum-verified package file is accepted), `-profile <canonical>`, `-output <file>` (JSON `OperationOutcome`), `-tx n/a` (no terminology server), `-no-http-access` (works once the package cache is populated), `-show-message-ids`. Several input files in one launch produce a `Bundle` of `OperationOutcome`s, each tagged with the `operationoutcome-file` extension.
- **Exit status is not a verdict.** The jar sometimes exits `0` with errors in the output and sometimes `1`. The wrapper reads the output file and treats a missing file as engine failure.
- **Server mode is built in.** `validator_cli.jar server <port>` loads the engine once and serves `POST /validateResource?profile=<url>` on loopback only, returning an `OperationOutcome`. `POST /stop` stops it. A `-nonce` value is echoed in an `X-Validator-Nonce` response header, which the wrapper uses to confirm it reached its own process. The separate validator-wrapper project is not needed.
- **Extensions:** message id is `http://hl7.org/fhir/StructureDefinition/operationoutcome-message-id` (`valueCode`), line is `operationoutcome-issue-line`, column is `operationoutcome-issue-col`. Some issues (for example lenient JSON parse errors) have no message id, so the issue code is the fallback rule id. The `operationoutcome-issue-context` extension often names a profile unrelated to the issue, so it is not used.
- **Profile signposts** (`VALIDATION_VAL_PROFILE_SIGNPOST*`) are information notes saying which profile was checked. The batch CLI emits them and the server does not, so they are dropped to keep both backends identical.
- **IG publication status:** both versions are authorized publications in the HL7 package registry and `package-list.json`. `1.0.1` is STU 1 trial use (2024-04-16). `2.0.0` is STU 2 trial use (2025-10-03) and is the current published version; it is not a continuous build.
- **Top-level profile:** `us-pathology-bundle` exists only in `2.0.0`. `1.0.1` has three bundle profiles: the Exchange Bundle (a `transaction`), the Reporting Bundle (a MedMorph `message` wrapping a MessageHeader and Content Bundle) and the Content Bundle. The Exchange Bundle is the default for `1.0.1` because `2.0.0` replaces it with `us-pathology-bundle`. A declared Reporting or Content Bundle profile in `Bundle.meta.profile` is honoured.
- **Package footprint:** the validator resolves about 25 dependency packages (US Core 3.1.1/5.0.1/6.1.0, THO, VSAC stubs, extensions), about 1.4 GB on disk. `sdc-validate fetch` downloads them once.
- **Timing:** a cold batch launch takes 6–18 s depending on cache state. In server mode the first request after start took about 1 s and later requests about 50 ms.

## Consequences

- FHIR validation needs Java 17+ and a one-time `sdc-validate fetch` with network access. Copying the cache directory pre-seeds an air-gapped machine.
- Offline runs cannot check LOINC, SNOMED CT, UCUM or VSAC membership; reports say so in a coverage notice and the validator reports those checks as warnings, not errors.
- Upgrading the validator or an IG means updating `catalog.json` and re-recording `tests/fixtures/fhir/recorded/` with `scripts/record_fhir_fixtures.py`. The `fhir_engine` CI job fails when recordings drift from the pinned engine.
