#!/usr/bin/env python3
"""Verify complete 2022-12-22..2023-12-29 A-share rights-issue coverage.

The official 2023 Shanghai and Shenzhen statistical yearbooks contain complete
tables of rights issues whose ex-dates fall in the annual window.  This audit
checks those exact source bytes and requires their rows to equal the TDX
retrospective candidate set.  It does not prove historical intraday
availability or authorize an event panel.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

from uq.contracts.gate_contracts import sha256_json
from uq.errors import ContractError


SSE_TEXT_SHA256 = "15bdb2e2daa044fc88a6856436a30077001f673b926c7151dcf4fd199f6108e0"
SSE_PDF_SHA256 = "f1bdf5dca340c85a475f9131e501d16057ccc2ade03347e0a995bf45b552c023"
SZSE_TEXT_SHA256 = "2b44d938e8f11cd22d101a513a5753dd4ed49020786e3a9daef6702b9e0549ab"
SZSE_PDF_SHA256 = "954a719859b3767ffa3ed4d1ca3b50803549bcaca6366925a194d27f12be0bb4"
_SSE_TABLE = re.compile(
    r"上市公司配股\s+Allotment in 2023\s+"
    r"股票代码\s+股票简称\s+股权登记日\s+除权除息日\s+配股上市日\s+配股价\s+配股比例"
)
_SZSE_TABLE = re.compile(
    r"4\. 配股\s+RIGHTS ISSUES\s+"
    r"代码\s+股票名称\s+配股价\s+实际配股数\s+集资金额\s+除权日期\s+配股上市交易日\s+配股方案"
)
_SSE_ROW = re.compile(
    r"^\s*(\d{6})\s+(\S+)\s+"
    r"(\d{4})\.\s*(\d{2})\.\s*(\d{2})\s+"
    r"(\d{4})\.\s*(\d{2})\.\s*(\d{2})\s+"
    r"(\d{4})\.\s*(\d{2})\.\s*(\d{2})\s+"
    r"([0-9]+(?:\.[ \t]*[0-9]+)?)\s+"
    r"([0-9]+(?:\.[ \t]*[0-9]+)?)\s*$"
)
_SZSE_ROW = re.compile(
    r"^\s*(\d{6})\s+(\S+)\s+([0-9]+(?:\.[0-9]+)?)\s+"
    r".*?\s+(\d{2})/(\d{2})/(\d{4})\s+"
    r"\d{2}/\d{2}/\d{4}\s+每10股配([0-9]+(?:\.[0-9]+)?)股.*$"
)


def _canonical_date(value: str, label: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"{label} is not a canonical date") from exc
    if parsed.isoformat() != value:
        raise ContractError(f"{label} is not a canonical date")
    return parsed


def _instrument(code: str) -> str:
    if len(code) != 6 or not code.isdigit():
        raise ContractError("rights-issue security code is invalid")
    return f"{code}.{'XSHG' if code.startswith('6') else 'XSHE'}"


def _parse_sse(text: str) -> list[dict[str, Any]]:
    match = _SSE_TABLE.search(text)
    if match is None:
        raise ContractError("SSE 2023 rights-issue table is missing")
    rows: list[dict[str, Any]] = []
    for line in text[match.end():].splitlines()[:20]:
        found = _SSE_ROW.match(line)
        if found is None:
            if rows and not line.strip():
                break
            continue
        code, _, year, month, day, ex_year, ex_month, ex_day, _, _, _, _, ratio = (
            found.groups()
        )
        record_date = date(int(year), int(month), int(day)).isoformat()
        ex_date = date(int(ex_year), int(ex_month), int(ex_day)).isoformat()
        rows.append({
            "instrument": _instrument(code),
            "record_date": record_date,
            "ex_date": ex_date,
            "rights_per_share": float(re.sub(r"\s+", "", ratio)) / 10,
            "exchange": "SSE",
        })
    return rows


def _parse_szse(text: str) -> list[dict[str, Any]]:
    match = _SZSE_TABLE.search(text)
    if match is None:
        raise ContractError("SZSE 2023 rights-issue table is missing")
    rows: list[dict[str, Any]] = []
    for line in text[match.end():].splitlines()[:30]:
        if line.strip().startswith("合计"):
            break
        found = _SZSE_ROW.match(line)
        if found is None:
            continue
        code, _, _, month, day, year, ratio = found.groups()
        rows.append({
            "instrument": _instrument(code),
            "ex_date": date(int(year), int(month), int(day)).isoformat(),
            "rights_per_share": float(ratio) / 10,
            "exchange": "SZSE",
        })
    return rows


def _tdx_events(report: dict[str, Any]) -> list[dict[str, Any]]:
    if (report.get("kind") != "retrospective_annual_rights_tdx_candidate"
            or report.get("status") != "diagnostic_only_no_pit_or_independent_quality"
            or not isinstance(report.get("evidence"), list)):
        raise ContractError("annual rights TDX report lineage is invalid")
    rows = []
    for evidence in report["evidence"]:
        if not isinstance(evidence, dict):
            raise ContractError("annual rights TDX evidence row is malformed")
        symbol = evidence.get("symbol")
        target = evidence.get("target_date")
        target_rows = evidence.get("target_rows")
        if (not isinstance(symbol, str) or not symbol.isdigit()
                or len(symbol) != 6 or not isinstance(target_rows, list)
                or len(target_rows) != 1 or not isinstance(target_rows[0], dict)
                or target_rows[0].get("category") != 1
                or float(target_rows[0].get("peigu") or 0) <= 0):
            raise ContractError("annual rights TDX evidence is not one rights implementation")
        _canonical_date(target, "TDX rights ex-date")
        rows.append({"instrument": _instrument(symbol), "ex_date": target})
    return rows


def _issuer_result_events(report: dict[str, Any]) -> list[dict[str, Any]]:
    if (report.get("kind") != "annual_rights_issuer_result_crosscheck_v1"
            or not isinstance(report.get("rows"), list)):
        raise ContractError("annual rights issuer-result report lineage is invalid")
    rows = []
    for evidence in report["rows"]:
        if (not isinstance(evidence, dict)
                or evidence.get("issuer_success_term_found") is not True
                or evidence.get("issuer_ex_date_term_found") is not True
                or not isinstance(evidence.get("issuer_result_notice_pdf_path"), str)
                or not isinstance(evidence.get("issuer_result_notice_pdf_sha256"), str)):
            raise ContractError("annual rights issuer-result evidence is incomplete")
        symbol = evidence.get("symbol")
        ex_date = evidence.get("target_ex_date")
        if not isinstance(symbol, str) or not symbol.isdigit() or len(symbol) != 6:
            raise ContractError("annual rights issuer-result security code is invalid")
        _canonical_date(ex_date, "issuer-result rights ex-date")
        rows.append({"instrument": _instrument(symbol), "ex_date": ex_date})
    return rows


def audit_annual_rights_coverage(
    sse_text: str,
    szse_text: str,
    tdx_report: dict[str, Any],
    issuer_result_report: dict[str, Any],
    *,
    window_start: str,
    window_end: str,
) -> dict[str, Any]:
    """Compare the complete official annual tables with the TDX candidate set."""
    start = _canonical_date(window_start, "rights-coverage window start")
    end = _canonical_date(window_end, "rights-coverage window end")
    if end < start:
        raise ContractError("rights-coverage window is reversed")
    official = [*_parse_sse(sse_text), *_parse_szse(szse_text)]
    if not official:
        raise ContractError("official rights-issue table produced no rows")
    official_keys = [(row["instrument"], row["ex_date"]) for row in official]
    if len(official_keys) != len(set(official_keys)):
        raise ContractError("official rights-issue table contains duplicate keys")
    for row in official:
        if not start.isoformat() <= row["ex_date"] <= end.isoformat():
            raise ContractError("official rights issue lies outside the audit window")

    tdx = _tdx_events(tdx_report)
    tdx_keys = [(row["instrument"], row["ex_date"]) for row in tdx]
    if len(tdx_keys) != len(set(tdx_keys)):
        raise ContractError("TDX rights-issue candidates contain duplicate keys")
    if set(tdx_keys) != set(official_keys):
        raise ContractError("official and TDX rights-issue ex-date sets differ")
    issuer_result = _issuer_result_events(issuer_result_report)
    issuer_keys = [(row["instrument"], row["ex_date"]) for row in issuer_result]
    if len(issuer_keys) != len(set(issuer_keys)):
        raise ContractError("issuer-result rights evidence contains duplicate keys")
    if set(issuer_keys) != set(official_keys):
        raise ContractError("official and issuer-result rights-issue ex-date sets differ")
    return {
        "kind": "annual_rights_complete_coverage_audit",
        "record_version": 1,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "official_events": sorted(official, key=lambda row: (row["ex_date"], row["instrument"])),
        "tdx_events": sorted(tdx, key=lambda row: (row["ex_date"], row["instrument"])),
        "issuer_result_events": sorted(
            issuer_result, key=lambda row: (row["ex_date"], row["instrument"])
        ),
        "event_count": len(official),
        "complete_window_rights_coverage_verified": True,
        "historical_open_visibility_verified": False,
        "issuer_result_notice_coverage_verified": True,
        "scope": (
            "Official 2023 SSE and SZSE annual rights-issue tables cover all "
            "A-share ex-dates in the requested window; annual source tables do not "
            "prove intraday publication or historical vendor vintage."
        ),
    }


def _read_text(path: Path, expected: str, label: str) -> str:
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ContractError(f"{label} is unavailable") from exc
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ContractError(f"{label} checksum mismatch")
    return text


def _verify_pdf(path: Path, expected: str, label: str) -> None:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ContractError(f"{label} is unavailable") from exc
    if not raw.startswith(b"%PDF-") or hashlib.sha256(raw).hexdigest() != expected:
        raise ContractError(f"{label} checksum mismatch")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sse-text", type=Path, required=True)
    parser.add_argument("--sse-pdf", type=Path, required=True)
    parser.add_argument("--szse-text", type=Path, required=True)
    parser.add_argument("--szse-pdf", type=Path, required=True)
    parser.add_argument("--tdx-report", type=Path, required=True)
    parser.add_argument("--issuer-result-report", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    sse_text = _read_text(args.sse_text, SSE_TEXT_SHA256, "SSE 2023 yearbook text")
    szse_text = _read_text(args.szse_text, SZSE_TEXT_SHA256, "SZSE 2023 yearbook text")
    _verify_pdf(args.sse_pdf, SSE_PDF_SHA256, "SSE 2023 yearbook PDF")
    _verify_pdf(args.szse_pdf, SZSE_PDF_SHA256, "SZSE 2023 yearbook PDF")
    try:
        tdx_raw = args.tdx_report.read_bytes()
        report_input = json.loads(tdx_raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError("annual rights TDX report is unavailable") from exc
    if not isinstance(report_input, dict):
        raise ContractError("annual rights TDX report must be an object")
    try:
        issuer_raw = args.issuer_result_report.read_bytes()
        issuer_input = json.loads(issuer_raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError("annual rights issuer-result report is unavailable") from exc
    if not isinstance(issuer_input, dict):
        raise ContractError("annual rights issuer-result report must be an object")
    for row in issuer_input.get("rows", []):
        if not isinstance(row, dict):
            raise ContractError("annual rights issuer-result report is malformed")
        _verify_pdf(
            Path(row.get("issuer_result_notice_pdf_path", "")),
            row.get("issuer_result_notice_pdf_sha256", ""),
            "issuer rights-result PDF",
        )
    summary = audit_annual_rights_coverage(
        sse_text,
        szse_text,
        report_input,
        issuer_input,
        window_start=args.start.isoformat(),
        window_end=args.end.isoformat(),
    )
    report = {
        **summary,
        "sources": {
            "sse": {
                "text_path": str(args.sse_text),
                "text_sha256": SSE_TEXT_SHA256,
                "pdf_path": str(args.sse_pdf),
                "pdf_sha256": SSE_PDF_SHA256,
            },
            "szse": {
                "text_path": str(args.szse_text),
                "text_sha256": SZSE_TEXT_SHA256,
                "pdf_path": str(args.szse_pdf),
                "pdf_sha256": SZSE_PDF_SHA256,
            },
            "tdx_report_path": str(args.tdx_report),
            "tdx_report_sha256": hashlib.sha256(tdx_raw).hexdigest(),
            "issuer_result_report_path": str(args.issuer_result_report),
            "issuer_result_report_sha256": hashlib.sha256(issuer_raw).hexdigest(),
        },
    }
    report["report_digest_sha256"] = sha256_json(report)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, sort_keys=True, indent=2)
        output.write("\n")
    print(json.dumps({
        "out": str(args.out),
        "event_count": summary["event_count"],
        "complete_window_rights_coverage_verified": True,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
