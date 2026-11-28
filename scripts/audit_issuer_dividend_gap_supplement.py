#!/usr/bin/env python3
"""Check pinned issuer PDFs for annual dividend keys missed by the index search.

The report is retrospective evidence about seven source keys, not an approved
event panel or proof that all issuer notices have been found.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from uq.errors import ContractError


_HOSTS = {"disc.static.szse.cn", "static.cninfo.com.cn", "epaper.cs.com.cn", "www.crecg.com"}
_CODE = re.compile(r"[0-9]{6}\.(?:XSHE|XSHG)")
_SHA = re.compile(r"[0-9a-f]{64}")


def _read_pinned(path: Path, expected: str) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ContractError("issuer supplement input is unavailable") from exc
    if _SHA.fullmatch(expected) is None or hashlib.sha256(raw).hexdigest() != expected:
        raise ContractError("issuer supplement input checksum mismatch")
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractError("issuer supplement input is invalid JSON") from exc
    if not isinstance(value, dict):
        raise ContractError("issuer supplement input must be an object")
    return value


def _pdf_text(path: Path) -> str:
    try:
        return subprocess.check_output(["pdftotext", "-layout", str(path), "-"],
                                       text=True, stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ContractError("issuer supplement PDF text is unavailable") from exc


def audit_supplement(
    source: dict[str, Any], discovery: dict[str, Any], manifest: dict[str, Any],
    *, source_sha256: str, pdf_root: Path,
    text_reader: Callable[[Path], str] = _pdf_text,
) -> dict[str, Any]:
    if (source.get("status") != "retrospective_source_diagnostic"
            or discovery.get("kind") != "issuer_notice_discovery_diagnostic"
            or discovery.get("source_audit_sha256") != source_sha256
            or manifest.get("kind") != "issuer_dividend_gap_supplement_input"
            or manifest.get("record_version") != 1
            or not isinstance(source.get("events"), list)
            or not isinstance(discovery.get("results"), list)
            or not isinstance(manifest.get("entries"), list)
            or not manifest["entries"]):
        raise ContractError("issuer supplement input lineage is invalid")
    if any(not isinstance(row, dict) or not isinstance(row.get("instrument"), str)
           or not isinstance(row.get("ex_date"), str)
           for row in source["events"] + discovery["results"]):
        raise ContractError("issuer supplement source row is malformed")
    source_by_key = {(row["instrument"], row["ex_date"]): row for row in source["events"]}
    discovery_by_key = {(row["instrument"], row["ex_date"]): row
                        for row in discovery["results"]}
    if (len(source_by_key) != len(source["events"])
            or len(discovery_by_key) != len(discovery["results"])):
        raise ContractError("issuer supplement input has duplicate source keys")
    checked = []
    seen: set[tuple[str, str]] = set()
    for entry in manifest["entries"]:
        if not isinstance(entry, dict):
            raise ContractError("issuer supplement entry is malformed")
        instrument, ex_date = entry.get("instrument"), entry.get("ex_date")
        if (not isinstance(instrument, str) or _CODE.fullmatch(instrument) is None
                or not isinstance(ex_date, str)):
            raise ContractError("issuer supplement key is invalid")
        key = (instrument, ex_date)
        if key in seen:
            raise ContractError("issuer supplement key is duplicated")
        seen.add(key)
        original, found = source_by_key.get(key), discovery_by_key.get(key)
        if (original is None or found is None or original.get("status") != "selected"
                or found.get("status") != "no_exact_candidate"
                or found.get("candidates") != []
                or found.get("source_record_ids") != [original.get("record_id")]
                or found.get("implementation_dates") != [original.get("implementation_announcement_date")]
                or entry.get("record_id") != original.get("record_id")
                or entry.get("implementation_date") != original.get("implementation_announcement_date")
                or entry.get("record_date") != original.get("record_date")):
            raise ContractError("issuer supplement key is not an exact unresolved source event")
        try:
            per_share = Decimal(str(original["gross_cash_per_share"]))
            if not isinstance(entry.get("stated_cash"), str):
                raise TypeError
            stated = Decimal(entry["stated_cash"])
        except (InvalidOperation, KeyError, TypeError) as exc:
            raise ContractError("issuer supplement cash amount is invalid") from exc
        unit = entry.get("stated_cash_unit")
        if (not per_share.is_finite() or not stated.is_finite() or per_share <= 0
                or stated <= 0 or unit not in {"per_share", "per_10_shares"}
                or per_share != stated / (10 if unit == "per_10_shares" else 1)
                or original.get("stock_div_per_share") != 0
                or original.get("capitalization_shares_per_share") != 0):
            raise ContractError("issuer supplement source economics disagree")
        url = entry.get("url")
        try:
            parsed = urlparse(url) if isinstance(url, str) else None
        except ValueError as exc:
            raise ContractError("issuer supplement PDF URL is invalid") from exc
        if (parsed is None or parsed.scheme != "https" or parsed.netloc not in _HOSTS
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or not parsed.path.lower().endswith(".pdf")):
            raise ContractError("issuer supplement PDF URL is invalid")
        filename = f"{instrument}.pdf"
        if entry.get("file") != filename or _SHA.fullmatch(str(entry.get("sha256"))) is None:
            raise ContractError("issuer supplement PDF binding is invalid")
        path = pdf_root / filename
        if path.is_symlink() or not path.is_file():
            raise ContractError("issuer supplement PDF is unavailable")
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ContractError("issuer supplement PDF is unavailable") from exc
        if (not raw.startswith(b"%PDF-") or len(raw) > 10_000_000
                or hashlib.sha256(raw).hexdigest() != entry["sha256"]):
            raise ContractError("issuer supplement PDF checksum mismatch")
        pdf_text = text_reader(path)
        if not isinstance(pdf_text, str):
            raise ContractError("issuer supplement PDF text is invalid")
        flattened = re.sub(r"\s+", "", pdf_text)
        anchors = ("cash_anchor", "record_date_anchor", "ex_date_anchor")
        if (instrument[:6] not in flattened
                or any(not isinstance(entry.get(name), str) or len(entry[name]) < 8
                       or re.sub(r"\s+", "", entry[name]) not in flattened
                       for name in anchors)):
            raise ContractError("issuer supplement PDF text anchors are missing")
        checked.append({"instrument": instrument, "ex_date": ex_date,
                        "record_date": original["record_date"],
                        "implementation_date": original["implementation_announcement_date"],
                        "source_record_id": original["record_id"],
                        "gross_cash_per_share": str(per_share), "url": url,
                        "pdf_sha256": entry["sha256"],
                        "source_index_status": "no_exact_candidate",
                        "evidence_status": "retrospective_text_anchor_match"})
    return {"checked_count": len(checked), "entries": sorted(checked, key=lambda r: r["instrument"]),
            "historical_supplier_vintage_verified": False,
            "issuer_economic_approval": False, "full_window_coverage_verified": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source-audit", "discovery-report", "supplement-input"):
        parser.add_argument(f"--{name}", type=Path, required=True)
        parser.add_argument(f"--{name}-sha256", required=True)
    parser.add_argument("--pdf-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    source = _read_pinned(args.source_audit, args.source_audit_sha256)
    discovery = _read_pinned(args.discovery_report, args.discovery_report_sha256)
    manifest = _read_pinned(args.supplement_input, args.supplement_input_sha256)
    summary = audit_supplement(source, discovery, manifest,
                               source_sha256=args.source_audit_sha256, pdf_root=args.pdf_root)
    report = {"kind": "issuer_dividend_gap_supplement_diagnostic", "record_version": 1,
              "source_audit_sha256": args.source_audit_sha256,
              "discovery_report_sha256": args.discovery_report_sha256,
              "supplement_input_sha256": args.supplement_input_sha256, **summary}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, sort_keys=True, indent=2)
        output.write("\n")
    print(json.dumps({"out": str(args.out), "checked_count": summary["checked_count"],
                      "sha256": hashlib.sha256(args.out.read_bytes()).hexdigest()},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
