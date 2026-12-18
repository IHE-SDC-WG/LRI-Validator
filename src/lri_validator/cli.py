from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path

from .content_rules import validate_content
from .fhir import DEFAULT_IG_VERSION, IG_VERSIONS, EngineUnavailable, looks_like_fhir, validate_fhir_many
from .fhir.engine import BatchEngine, WarmEngine, WarmValidator, clear_state, write_state
from .fhir.packages import fetch as fetch_packages, find_java, ig_release
from .seer import DiskCache, MemoryCache, UrllibTransport, load_api_key
from .validator import UnsupportedInputError, validate_message


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lri-validate", description="Validate one NAACCR LRI ORU_R01 message.")
    parser.add_argument("path", help="Message file path, or - for standard input")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--content", action="store_true", help="Run the optional online SEER registry-content checks")
    parser.add_argument("--no-cache", action="store_true", help="Do not use the on-disk SEER response cache")
    return parser


def _text(report: object, label: str = "NAACCR LRI", *, show_profile: bool = False) -> str:
    lines = [
        f"{label}: {'PASS' if report.valid else 'FAIL'}",
        f"Style: {report.detected_report_style}",
    ]
    if show_profile:
        lines.append(f"Profile: {report.profile}")
    lines += [
        f"Findings: {report.counts['error']} error(s), {report.counts['warning']} warning(s), {report.counts['information']} information notice(s)",
    ]
    for finding in report.findings:
        line = f"line {finding.line_number}" if finding.line_number else "message"
        lines.append(f"{finding.severity.upper():11} {finding.rule_id:20} {finding.location} ({line}): {finding.message}")
    return "\n".join(lines)


def _content_text(report: object | None) -> str:
    if report is None:
        return "Registry content: SKIPPED because syntax validation found errors"
    if report.status == "not-applicable":
        label = "NOT APPLICABLE"
    elif report.status == "partial":
        label = "INCOMPLETE"
    else:
        label = "PASS" if report.valid else "FAIL"
    lines = [
        f"Registry content: {label}",
        f"Findings: {report.counts['error']} error(s), {report.counts['warning']} warning(s), {report.counts['information']} information notice(s)",
    ]
    for finding in report.findings:
        line = f"line {finding.line_number}" if finding.line_number else "message"
        lines.append(f"{finding.severity.upper():11} {finding.rule_id:20} {finding.location} ({line}): {finding.message}")
    lines.append(report.attribution)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.path == "-":
            value = sys.stdin.read()
        else:
            value = Path(args.path).read_text(encoding="utf-8-sig")
        report = validate_message(value)
    except (OSError, UnicodeError, UnsupportedInputError) as exc:
        print(f"lri-validate: {exc}", file=sys.stderr)
        return 2
    content_report = None
    if args.content and report.valid:
        api_key, warning = load_api_key()
        if warning:
            print(f"lri-validate: warning: {warning}", file=sys.stderr)
        transport = UrllibTransport(api_key) if api_key else None
        cache = MemoryCache() if args.no_cache else DiskCache()
        content_report = validate_content(
            value,
            transport=transport,
            cache=cache,
            syntax_valid=report.valid,
        )
    if args.format == "json":
        if args.content:
            envelope = {
                "schema_version": report.schema_version,
                "syntax": report.to_dict(),
                "content": content_report.to_dict() if content_report else None,
            }
            print(json.dumps(envelope, indent=2, ensure_ascii=False))
        else:
            print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        output = _text(report)
        if args.content:
            output += "\n\n" + _content_text(content_report)
        print(output)
    return 0 if report.valid and (content_report is None or content_report.valid) else 1


SDC_SUFFIXES = (".json", ".xml", ".hl7", ".er7", ".txt")


def _sdc_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sdc-validate",
        description=(
            "Validate HL7 v2 LRI messages and FHIR Cancer Pathology Data Sharing resources. "
            "Run `sdc-validate fetch` once before validating FHIR."
        ),
        epilog=(
            "Subcommands: `sdc-validate fetch` downloads the FHIR validator and IG packages; "
            "`sdc-validate serve` keeps a warm validator and a loopback POST /validate endpoint running."
        ),
    )
    parser.add_argument("paths", nargs="+", help="Files or directories to validate, or - for standard input")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--ig-version", choices=IG_VERSIONS, default=DEFAULT_IG_VERSION, help="FHIR IG version (default %(default)s)")
    parser.add_argument("--tx", metavar="URL", help="Terminology server for FHIR code checks; sends codes to that server")
    parser.add_argument(
        "--engine", choices=("batch", "warm"), default="batch",
        help="FHIR engine: batch launches the validator for this run; warm uses the one started by `sdc-validate serve` (default %(default)s)",
    )
    return parser


def _serve_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sdc-validate serve",
        description="Start a warm FHIR validator and a loopback POST /validate endpoint. Stop with Ctrl-C.",
    )
    parser.add_argument("--port", type=int, default=8780, help="Loopback port for POST /validate (default %(default)s)")
    parser.add_argument("--ig-version", choices=IG_VERSIONS, default=DEFAULT_IG_VERSION, help="FHIR IG version (default %(default)s)")
    parser.add_argument("--tx", metavar="URL", help="Terminology server for FHIR code checks; sends codes to that server")
    return parser


def _fetch_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sdc-validate fetch", description="Download and verify the FHIR validator and IG packages.")
    parser.add_argument("--ig-version", choices=IG_VERSIONS, action="append", help="Fetch only this IG version (repeatable)")
    return parser


def _expand(paths: list[str]) -> list[str]:
    expanded: list[str] = []
    for path in paths:
        candidate = Path(path)
        if path != "-" and candidate.is_dir():
            expanded.extend(
                str(child) for child in sorted(candidate.rglob("*"))
                if child.is_file() and child.suffix.lower() in SDC_SUFFIXES
            )
        else:
            expanded.append(path)
    return expanded


def _sdc_fetch(argv: list[str]) -> int:
    args = _fetch_parser().parse_args(argv)
    versions = tuple(args.ig_version or IG_VERSIONS)
    try:
        java = find_java()
        layout = fetch_packages(versions)
        engine = BatchEngine(layout, java=java)
        for version in versions:
            release = ig_release(version)
            print(f"Caching dependencies for {release.ruleset_version} ...")
            engine.prime(release)
    except (OSError, EngineUnavailable) as exc:
        print(f"sdc-validate fetch: {exc}", file=sys.stderr)
        return 2
    print(f"FHIR validator ready in {layout.root}")
    return 0


def _interrupt(*_: object) -> None:
    raise KeyboardInterrupt


def _sdc_serve(argv: list[str]) -> int:
    from .server import ValidationServer

    args = _serve_parser().parse_args(argv)
    validator = WarmValidator(ig_release(args.ig_version), tx=args.tx)
    server = None
    status = 0
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        started = time.monotonic()
        print(f"Starting FHIR validator for {validator.release.ruleset_version} ...", flush=True)
        validator.start()
        try:
            server = ValidationServer(args.port, engine=validator.engine(), ig_version=args.ig_version, tx=args.tx)
        except OSError as exc:
            print(f"sdc-validate serve: cannot listen on 127.0.0.1:{args.port}: {exc}", file=sys.stderr)
            return 2
        write_state(validator)
        print(f"FHIR validator ready in {time.monotonic() - started:.1f}s (log: {validator.log_path})")
        print(f"Listening on http://127.0.0.1:{server.server_port}/validate; `sdc-validate --engine warm` also uses this validator.", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except EngineUnavailable as exc:
        print(f"sdc-validate serve: {exc}", file=sys.stderr)
        status = 2
    except OSError as exc:
        print(f"sdc-validate serve: {exc}", file=sys.stderr)
        status = 2
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if server is not None:
                server.server_close()
            clear_state(validator)
            validator.stop()
        finally:
            signal.signal(signal.SIGTERM, previous)
    return status


def sdc_main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["fetch"]:
        return _sdc_fetch(argv[1:])
    if argv[:1] == ["serve"]:
        return _sdc_serve(argv[1:])
    args = _sdc_parser().parse_args(argv)
    paths = _expand(args.paths)
    if not paths:
        print("sdc-validate: no files to validate", file=sys.stderr)
        return 2
    reports: dict[int, object] = {}
    errors: dict[int, str] = {}
    labels: dict[int, str] = {}
    fhir: list[tuple[int, str]] = []
    for index, path in enumerate(paths):
        try:
            value = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            errors[index] = str(exc)
            continue
        if looks_like_fhir(value):
            fhir.append((index, value))
            continue
        try:
            reports[index] = validate_message(value)
            labels[index] = "NAACCR LRI"
        except UnsupportedInputError as exc:
            errors[index] = str(exc)
    if fhir:
        try:
            engine = WarmEngine.from_state() if args.engine == "warm" else None
            fhir_reports = validate_fhir_many([value for _, value in fhir], ig_version=args.ig_version, tx=args.tx, engine=engine)
        except (EngineUnavailable, UnsupportedInputError) as exc:
            for index, _ in fhir:
                errors[index] = f"FHIR validation unavailable: {exc}"
        else:
            for (index, _), report in zip(fhir, fhir_reports):
                reports[index] = report
                labels[index] = f"FHIR {report.ruleset_version}"
    for index in sorted(errors):
        print(f"sdc-validate: {paths[index]}: {errors[index]}", file=sys.stderr)
    single = len(args.paths) == 1 and (args.paths[0] == "-" or not Path(args.paths[0]).is_dir())
    if args.format == "json":
        if single:
            if 0 in reports:
                print(json.dumps(reports[0].to_dict(), indent=2, ensure_ascii=False))
        else:
            results = []
            for index, path in enumerate(paths):
                entry: dict[str, object] = {"path": path}
                if index in reports:
                    entry["report"] = reports[index].to_dict()
                else:
                    entry["error"] = errors[index]
                results.append(entry)
            print(json.dumps({"results": results}, indent=2, ensure_ascii=False))
    else:
        blocks = []
        for index, path in enumerate(paths):
            if index not in reports:
                continue
            block = _text(reports[index], labels[index], show_profile=labels[index] != "NAACCR LRI")
            blocks.append(block if single else f"== {path}\n{block}")
        if blocks:
            print("\n\n".join(blocks))
    if errors:
        return 2
    return 0 if all(report.valid for report in reports.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
