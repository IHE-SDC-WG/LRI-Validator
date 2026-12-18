# NAACCR LRI validator

This project validates one HL7 v2.5.1 `ORU^R01^ORU_R01` cancer-pathology message against locally computable requirements in the pinned May 2026 LRI ballot draft. It is an implementation aid, not an HL7 or NIST certification service.

Syntax validation is offline. An optional, user-started registry-content check can query the SEER API for site and histology compatibility, schema-specific field domains, hematopoietic morphology, NAACCR allowed codes, site recode, and multiple-primary rules.

The `sdc-validate` command also checks FHIR R4 resources against the HL7 Cancer Pathology Data Sharing IG using the official HL7 FHIR Validator. See [FHIR IG validation](#fhir-ig-validation).

## Funding acknowledgment

This work was conducted under the following Centers for Disease Control and Prevention (CDC) Notice of Funding Opportunity (NOFO):

- **NOFO number:** `CDC-RFA-DP-23-0008-03-CONT26`
- **Program:** National Partnerships to Promote Cancer Surveillance Standards and Support Data Quality and Operations of National Programs of Cancer Registries (NPCR)
- **CDC center:** National Center for Chronic Disease Prevention and Health Promotion (NCCDPHP)

## Browser use

A hosted copy is available at <https://ihe-sdc-wg.github.io/LRI-Validator/>. This is the simplest way to use the validator because no download or local server is needed.

To download a local copy:

1. Open the [LRI-Validator repository](https://github.com/IHE-SDC-WG/LRI-Validator).
2. Select the green **Code** button, then select **Download ZIP**. You can also use the [direct ZIP download](https://github.com/IHE-SDC-WG/LRI-Validator/archive/refs/heads/main.zip).
3. Find `LRI-Validator-main.zip` in the folder where your browser saves downloads and extract it.
4. Open the extracted `LRI-Validator-main` folder, then open its `dist` subfolder.
5. Open `naaccr-lri-validator.html` in a current browser.

The `.html` extension is intentional. This file is a local browser application, not a Windows `.exe`, and it does not require installation. See the [Quick User Guide](docs/NAACCR-LRI-Validator-Quick-User-Guide.docx) for illustrated instructions.

Paste a message, choose one `.hl7`, `.er7`, or `.txt` file, or load a synthetic example, then select **Validate message**. The example picker includes passing report styles and clearly labelled failing messages. The syntax check has no remote dependencies, makes no network requests, and does not use cookies or browser storage.

Some browser launch paths block scripts in a directly opened local HTML file. If the page reports that its controls did not start, serve the same file on the loopback interface from the repository root:

```sh
python3 -m http.server 8000 --bind 127.0.0.1 --directory dist
```

Then open <http://127.0.0.1:8000/naaccr-lri-validator.html>. Stop the optional server with `Ctrl-C`.

The on-screen Validation Report groups findings as Errors, Warnings, then Information. Within each group, message-level findings without a line number appear first and line-based findings follow message-line order. Missing required (`R`) fields are errors. Empty required-but-may-be-empty (`RE`) fields produce warnings when values are not known. Other rule-specific errors and warnings may also appear.

The finding list can be filtered by severity. Selecting a finding focuses the associated message line, and **Expected and source** opens the full requirement and source section. JSON and print reports omit the raw message and arbitrary clinical text.

## Registry content check (optional, online)

The content panel appears only after a syntax-valid message contains extractable registry codes. All bundled examples include independently synthetic site and histology data and can run the SEER check. Before any request, the panel lists each normalized message-derived item, its message line, and the value proposed for transmission. You must enter a [free SEER API key](https://api.seer.cancer.gov/login) and select **Check registry content**. Returned requests use readable descriptions; each description can be opened to inspect the exact method, URL, body, cache state, and HTTP status.

The browser sends only the extracted fields listed in the review panel. Primary site, histology, behavior, and diagnosis year are sent when applicable. Laterality is sent only when two order groups qualify for a multiple-primary comparison. Grade is checked locally against SEER reference data and is not sent. Follow-up calls also send SEER algorithm, version, schema, table, NAACCR item, and disease identifiers. The full HL7 message, patient identifiers, provider identifiers, facility identifiers, and arbitrary narrative text are never sent.

The extractor can read an ICD-O topography from the structured specimen type or source-site fields, SPM-4 and SPM-8, as well as from report observations. LRI does not carry a dedicated registry diagnosis-date item in this flow. When a year is available, the validator infers it from SPM-17 first and OBR-7 second, labels that source in the report, and includes a coverage notice.

These codes are sensitive clinical metadata. SEER and network operators can also observe the API account and source IP address. The page keeps the API key only in memory, sends it in the `X-SEERAPI-Key` header, and never includes it in reports. Close the tab on a shared workstation.

Results use pinned EOD 3.3, TNM 2.1, CS 02.05.50, and NAACCR 26 data. The SEER disease database and site-recode service expose mutable endpoints, so those cached responses expire after seven days. SEER currently documents a limit of 5,000 calls per 60 minutes per account. Each run has an additional local cap of 40 calls.

Content status has three meanings:

- `complete`: every applicable online check finished.
- `partial`: one or more checks were skipped because of missing codes, an ambiguous schema, no key, a request failure, or the call cap.
- `not-applicable`: no site or histology code was extracted, so no SEER request was needed.

A partial report can have no error findings, but the browser labels it **INCOMPLETE**, not PASS.

## Python and CLI

Python 3.10 or later is required. The package pins HL7apy 1.3.5 for HL7 v2.5.1 parsing.

```sh
uv sync --extra test
uv run lri-validate tests/fixtures/valid/cap-ecp.hl7
uv run lri-validate message.hl7 --format json
cat message.hl7 | uv run lri-validate -
```

Add `--content` to run the optional SEER checks. Set `SEER_API_KEY`, or create `~/.seerapi` containing an `apikey=` line. The CLI warns when that file is readable by group or other users.

```sh
SEER_API_KEY="..." uv run lri-validate --content tests/fixtures/valid/breast-synoptic-summary.hl7
uv run lri-validate --content --no-cache message.hl7 --format json
```

The default CLI text and JSON formats are unchanged. With `--content`, JSON becomes an envelope containing `syntax` and `content`; content is `null` when syntax errors prevent the online stage. The default cache is `${XDG_CACHE_HOME:-~/.cache}/lri-validator/seer/`. `--no-cache` uses a process-only memory cache.

CLI exit codes are `0` when completed checks contain no errors, `1` when syntax or content errors are found, and `2` for unreadable or unsupported input. A partial no-key or request-failure report exits `0` unless a completed local or online check found an error.

The public API is:

```python
from lri_validator import validate_content, validate_message

syntax_report = validate_message(message_text)
content_report = validate_content(message_text, syntax_valid=syntax_report.valid)
```

## FHIR IG validation

`sdc-validate` validates HL7 v2 messages and FHIR resources with one command. It detects each input's format: text starting with `MSH|` (or any other non-FHIR text) goes to the HL7 v2 LRI validator, and text starting with `{` or `<` goes to the FHIR validator. It accepts several files or directories. Directories are searched recursively for `.json`, `.xml`, `.hl7`, `.er7`, and `.txt` files.

FHIR verdicts come from the official [HL7 FHIR Validator](https://github.com/hapifhir/org.hl7.fhir.core) checking the [HL7 Cancer Pathology Data Sharing IG](https://hl7.org/fhir/us/cancer-reporting/) (`hl7.fhir.us.cancer-reporting`). FHIR validation needs Java 17 or later on `PATH` or in `JAVA_HOME`, and a one-time download:

```sh
uv run sdc-validate fetch
uv run sdc-validate tests/fixtures/fhir/valid/1.0.1/exchange-bundle.json
uv run sdc-validate --ig-version 2.0.0 tests/fixtures/fhir/valid/2.0.0/pathology-bundle.json --format json
uv run sdc-validate tests/fixtures/fhir/valid tests/fixtures/valid/cap-ecp.hl7
```

`fetch` downloads the pinned validator jar and IG packages, verifies their SHA-256 checksums, and runs the validator once per IG version with network access so it caches every dependency package (about 1.6 GB in total). Everything is stored under `${XDG_CACHE_HOME:-~/.cache}/lri-validator/fhir/`; the validator's `~/.fhir` directory is not used. To prepare an air-gapped machine, run `fetch` on a connected machine and copy that directory to the same location.

| Option | Meaning |
|---|---|
| `--ig-version 1.0.1` | STU 1, the default. Bundles are checked against the US Pathology Exchange Bundle unless `Bundle.meta.profile` declares the Reporting Bundle or Content Bundle. |
| `--ig-version 2.0.0` | STU 2 (published 2025-10-03). Bundles are checked against the US Pathology Bundle. |
| `--tx <url>` | Check codes against a FHIR terminology server. This sends the coded content of each resource to that server. |
| `--engine batch` | Launch the validator once for all FHIR inputs in the run. |
| `--engine warm` | Use the warm validator started by `sdc-validate serve`. Its `--ig-version` and `--tx` must match. |

FHIR validation is offline by default: the validator runs with `-tx n/a -no-http-access`, so it makes no network requests. Without a terminology server it cannot confirm LOINC, SNOMED CT, UCUM, or VSAC value-set membership. It reports those checks as warnings, and each report carries a coverage notice saying so.

Output uses the same report shape and exit codes as the HL7 v2 path. `ruleset_version` is the IG package and version, `profile` is the top-level profile checked, and each finding's `rule_id` is the validator's message id (or the issue code when it has none). A single file (or `-`) prints one report; several inputs or any directory print a text block per file, or JSON `{"results": [{"path": ..., "report": ...}]}`, even when the directory holds one file. Exit codes are `0` when no input has errors, `1` when any input has errors, and `2` when any input is unreadable or unsupported, or the FHIR engine is unavailable. A missing Java runtime, jar, or package cache is never reported as a pass.

### Warm validator and HTTP endpoint

Each batch run pays the validator's startup cost, about 6 to 20 seconds. `sdc-validate serve` pays it once and keeps the engine loaded:

```sh
uv run sdc-validate serve --ig-version 1.0.1 --port 8780
curl -s -X POST --data-binary @tests/fixtures/fhir/valid/1.0.1/exchange-bundle.json http://127.0.0.1:8780/validate
uv run sdc-validate --engine warm tests/fixtures/fhir/valid/1.0.1
```

`serve` starts the official validator's built-in server on a random loopback port, then listens on `127.0.0.1:<port>` (default `8780`). `POST /validate` takes one HL7 v2 message or FHIR resource as the request body and returns the same JSON report as `--format json`. It responds `400` for unreadable or unsupported input and `503` when the FHIR engine is unavailable. FHIR requests run one at a time; a client that stalls for 30 seconds is disconnected without blocking other requests. Requests after startup take tens of milliseconds. `sdc-validate --engine warm` finds the running validator through `warm.json` in the cache directory and confirms its identity with a per-start nonce. Stop the server with `Ctrl-C`. Both servers listen on loopback only; other users on the same machine can reach them.

`lri-validate` is unchanged and does not validate FHIR. The single-file HTML page does not validate FHIR either.

## Coverage boundary

The syntax catalog covers message identity, delimiters, segment structure, required and expected-when-known fields, cardinality, set IDs, NG-FRU and NAACCR profile identifiers (LRI-2/LRI-3 on MSH-21), the eight NAACCR identifier rules, HD_04 assigning-authority components and types (MSH-3 to MSH-6, XCN_03.9/.14, XON_04.6), XCN_03 required and excluded components on every NAACCR provider field, local date/status relationships, the five report styles, table-listed report/section LOINCs, OBX-4 patterns, CAP eCP identifier/repeat/link syntax, and draft-enumerated SPM-9 laterality codes.

FHIR coverage is whatever the pinned validator checks for the selected IG version: structure, cardinality, slicing, fixed values, FHIRPath invariants, references between Bundle entries, and terminology bindings that can be checked without a server. References outside the Bundle are not resolved. See [decision 0003](docs/decisions/0003-fhir-official-validator.md) for the engine choice.

The optional content stage uses conservative extraction. Conflicting candidates are skipped. It does not claim complete cancer staging, reportability determination, CAP eCP dictionary validation, or full terminology membership. Schema field checks apply only when the selected SEER schema publishes a table for an extracted value.

## Build and test

`src/lri_validator/catalog.json` is the versioned source for constants, severity, source references, content configuration, and coverage notices. The HTML build injects that catalog and both JavaScript engines.

```sh
uv run python scripts/build_html.py
uv run pytest
git diff --check
```

Tests are offline. `tests/fixtures/seer/` contains recorded public SEER responses keyed by canonical method, URL, and body. Maintainers can refresh them with a real key:

```sh
SEER_API_KEY="..." uv run python scripts/record_seer_fixtures.py
```

FHIR tests run offline against recorded validator output in `tests/fixtures/fhir/recorded/`, keyed by IG version, profile, and input digest. Tests marked `fhir_engine` run the real validator; they skip when Java or the fetched cache is missing, and a separate CI job runs them with Java installed. Valid FHIR fixtures live in `tests/fixtures/fhir/valid/<ig-version>/`, and negative cases in `tests/fixtures/fhir/negative/cases.json` are JSON Patch edits of those fixtures. After changing fixtures or pinned versions, re-record with a real engine:

```sh
uv run sdc-validate fetch
uv run python scripts/record_fhir_fixtures.py
uv run pytest -m fhir_engine
```

The build is deterministic. The tracked HTML contains exactly one `fetch(` call site, restricted to `https://api.seer.cancer.gov/rest/`, and has no external script, style, image, form, or link attributes.

Current artifact SHA-256:

```text
66decb441e5c9334c844615b9cb10c0d132ab10bbb58e14f9e5d0a867d6db69a  dist/naaccr-lri-validator.html
```

## Privacy

Local syntax validation does not transmit or persist the message. The optional content check transmits only the values disclosed in its panel. Reports and cache entries contain normalized registry codes, public SEER response data, and request metadata; they do not contain the raw message or arbitrary narrative text.

All tracked HL7 fixtures are independently synthetic and contain no patient, provider, facility, accession, or message values copied from a real source. See [NOTICE.md](NOTICE.md) for attribution and use limits.
