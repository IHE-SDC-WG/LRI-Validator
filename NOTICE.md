# Notice

The validator rules were developed from the supplied review copy of **HL7 Version 2.5.1 Implementation Guide: Laboratory Results Interface (LRI), Edition 6, May 2026 ballot draft**, dated March 17, 2026. The source document is not distributed by this repository.

HL7 and Health Level Seven are marks of Health Level Seven International. Use of the draft as a technical source does not imply endorsement, certification, or conformance approval by HL7 International.

NIST's public LRI Validation Suite informed the neutral context-free interaction pattern. This project does not use NIST branding and is not operated or endorsed by NIST.

CAP and electronic Cancer Protocol (eCP) are referenced only to identify the message format described by the ballot draft. This project does not distribute or validate against CAP-controlled eCP artifacts.

LOINC is a registered trademark of Regenstrief Institute, Inc. SNOMED CT is owned by SNOMED International. The project embeds only small code sets completely enumerated in the pinned draft and does not redistribute full terminology releases.

The optional registry-content checks use the SEER API provided by the Surveillance, Epidemiology, and End Results Program of the National Cancer Institute. SEER API use requires an account and is governed by the current terms at <https://api.seer.cancer.gov/terms>. Those terms require acknowledgement of SEER's contribution and citation of <https://api.seer.cancer.gov/>. SEER API datasets are United States Government datasets.

This project is not operated, sponsored, certified, or endorsed by the National Cancer Institute, the SEER Program, Information Management Services, Inc., or NAACCR. Recorded SEER responses under `tests/fixtures/seer/` are retained only for deterministic offline tests and should be refreshed when pinned API contracts change.

FHIR validation runs the **HL7 FHIR Validator** (`validator_cli.jar`, <https://github.com/hapifhir/org.hl7.fhir.core>), published by HL7 International and the HAPI FHIR project under the Apache License 2.0. The jar is not distributed by this repository; `sdc-validate fetch` downloads the pinned release from GitHub and verifies its SHA-256.

FHIR checks use the **HL7 FHIR Implementation Guide: Cancer Pathology Data Sharing** (`hl7.fhir.us.cancer-reporting`, releases 1.0.1 and 2.0.0) and the packages it depends on, including US Core and HL7 Terminology. These packages are published by HL7 International and downloaded from the FHIR package registry at <https://packages.fhir.org/>; they are not distributed by this repository. HL7 releases FHIR specification content under CC0; some packages include terminology content (for example LOINC and SNOMED CT) that remains subject to its owners' terms. FHIR is a registered trademark of HL7 International. A passing FHIR report reflects the pinned validator's output and is not an HL7 conformance certification.

All tracked FHIR fixtures under `tests/fixtures/fhir/` are independently synthetic. Recorded `OperationOutcome` files under `tests/fixtures/fhir/recorded/` are validator output for those fixtures, kept for deterministic offline tests.
