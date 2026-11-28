#!/usr/bin/env python3
"""Build the 2022-2023 corporate-action review v5 from pinned local audits.

The builder does not infer economic decisions.  It compiles decisions already
present in the restructuring, pure-share, cross-announcement and complete
rights-issue reports, verifies every issuer document against the governed
dividend source, and writes a new immutable review bundle.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import date
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

import pandas as pd

from uq.contracts.dividend_events import DividendEventStore
from uq.contracts.gate_contracts import sha256_json, validate_contract
from uq.errors import ContractError


REPORT_SHA256 = {
    "restructurings": "8763831b3b4fc27d47173cfa31c5d255003be0ad7ba6df71339cb4d2e4e0a64d",
    "mixed": "a3d55aaa6e4cb47cf5eec0f70c95109554c9e948d9f3ed6f55213b37f21d59f4",
    "pure_share": "9c9efc6e043f8fe1156ac3bc998290ab0fa092d3c6a59377cb3d9e43240fac76",
    "cross_announcement": "5da17e5d627d07c8c25d27e59623f9e0a7ca0d8fc61d862fed74b32370358da3",
    "rights": "ff16ac2ed12ebc35774fdb57b98ec079f30b4f850491c3a3a6d7a96d29ff2e29",
}
DIVIDEND_SOURCE_AUDIT_SHA256 = (
    "4365d35e4436852b84bd9199b9722135bf30d17bb766331cf206dfd33977fd98"
)
_CODE = re.compile(r"[0-9]{6}\.(?:XSHG|XSHE|XBSE)")
_SHA = re.compile(r"[0-9a-f]{64}")


def _read_json(path: Path, expected: str, label: str) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError(f"{label} is unavailable or malformed") from exc
    if hashlib.sha256(raw).hexdigest() != expected or not isinstance(value, dict):
        raise ContractError(f"{label} checksum or shape mismatch")
    return value


def _verify_source(path: Path, expected: str, label: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ContractError(f"{label} source document is unavailable")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ContractError(f"{label} source document is unavailable") from exc
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ContractError(f"{label} source document checksum mismatch")
    return raw


def _source_rows(dividend_root: Path, start: str, end: str) -> dict[tuple[str, str], list[dict]]:
    store = DividendEventStore(dividend_root)
    grouped: dict[tuple[str, str], list[dict]] = {}
    for announcement in store.list_partitions():
        events = store.read_events(announcement)
        if events.empty:
            continue
        implemented = events.loc[events["div_proc"].astype(str) == "实施"]
        for row in implemented.to_dict(orient="records"):
            ex_date = row.get("ex_date")
            if ex_date is None or pd.isna(ex_date) or not start <= str(ex_date) <= end:
                continue
            grouped.setdefault((str(row["instrument"]), str(ex_date)), []).append({
                **row,
                "_announcement": announcement.isoformat(),
            })
    return grouped


def _missing(value: Any) -> bool:
    return value is None or value == "" or bool(pd.isna(value))


def _copy_document(
    source: Path,
    expected: str,
    sources_root: Path,
    relative_name: str,
    label: str,
) -> None:
    raw = _verify_source(source, expected, label)
    destination = sources_root / relative_name
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as output:
        output.write(raw)
    if hashlib.sha256(destination.read_bytes()).hexdigest() != expected:
        raise ContractError(f"{label} copied source checksum mismatch")


def _special_decisions(
    source_rows: dict[tuple[str, str], list[dict]],
    restructuring: dict[str, Any],
    mixed: dict[str, Any],
    sources_root: Path,
    start: str,
    end: str,
) -> list[dict[str, Any]]:
    if (restructuring.get("kind") != "annual_pure_share_issuer_crosscheck_v2"
            or restructuring.get("candidate_count") != 20
            or not isinstance(restructuring.get("rows"), list)
            or mixed.get("kind") != "annual_mixed_restructuring_issuer_crosscheck_v1"
            or mixed.get("conservative_panel_treatment_candidate")
            != "special_action_full_window_exclusion"):
        raise ContractError("special-action source report lineage is invalid")
    raw_entries = [
        {
            "instrument": row["instrument"],
            "ex_date": row["ex_date"],
            "record_id": row["record_id"],
            "source_announcement_date": None,
            "source_path": Path(row["issuer_document_path"]),
            "source_sha256": row["issuer_document_sha256"],
            "reason": row["retrospective_economic_classification"],
            "expected_stock": row["tushare_stock_div_per_share"],
        }
        for row in restructuring["rows"]
    ]
    implementation = [
        document for document in mixed["issuer_documents"]
        if document.get("archive_url_date") == mixed["source_ann_date"]
    ]
    if len(implementation) != 1:
        raise ContractError("mixed restructuring implementation notice is ambiguous")
    mixed_entry = {
        "instrument": mixed["instrument"],
        "ex_date": mixed["ex_date"],
        "record_id": mixed["source_record_id"],
        "source_announcement_date": mixed["source_ann_date"],
        "source_path": Path(implementation[0]["local_path"]),
        "source_sha256": implementation[0]["sha256"],
        "reason": mixed["retrospective_economic_classification"],
        "expected_stock": mixed["tushare_stock_div_per_share"],
    }
    if start <= mixed_entry["ex_date"] <= end:
        raw_entries.append(mixed_entry)
    raw_entries = [entry for entry in raw_entries if start <= entry["ex_date"] <= end]
    decisions = []
    seen = set()
    for entry in raw_entries:
        instrument, ex_date = entry["instrument"], entry["ex_date"]
        if _CODE.fullmatch(instrument) is None or (instrument, ex_date) in seen:
            raise ContractError("special-action key is invalid or duplicated")
        seen.add((instrument, ex_date))
        revisions = source_rows.get((instrument, ex_date), [])
        matching = [row for row in revisions if row.get("record_id") == entry["record_id"]]
        if (len(matching) != 1
                or float(matching[0].get("stk_div") or 0) != float(entry["expected_stock"])):
            raise ContractError("special-action source record differs from its audit")
        announcement_date = entry["source_announcement_date"] or matching[0]["imp_ann_date"]
        suffix = entry["source_path"].suffix.lower() or ".bin"
        relative = f"sources/special/{instrument}-{ex_date}{suffix}"
        _copy_document(
            entry["source_path"], entry["source_sha256"], sources_root, relative,
            "special-action",
        )
        decisions.append({
            "instrument": instrument,
            "ex_date": ex_date,
            "source_announcement_date": announcement_date,
            "reason": entry["reason"],
            "source_document_path": relative,
            "source_document_sha256": entry["source_sha256"],
        })
    return sorted(decisions, key=lambda row: (row["ex_date"], row["instrument"]))


def _pure_share_decisions(
    source_rows: dict[tuple[str, str], list[dict]],
    triage: dict[str, Any],
    sources_root: Path,
    start: str,
    end: str,
) -> list[dict[str, Any]]:
    if (triage.get("kind") != "annual_pure_share_economic_triage_v1"
            or triage.get("candidate_count") != 59
            or not isinstance(triage.get("rows"), list)):
        raise ContractError("pure-share triage report lineage is invalid")
    decisions = []
    seen = set()
    for row in triage["rows"]:
        instrument, ex_date = row.get("instrument"), row.get("ex_date")
        if not start <= str(ex_date) <= end:
            continue
        key = (instrument, ex_date)
        if (_CODE.fullmatch(str(instrument)) is None or key in seen
                or row.get("source_cash_fields_both_null") is not True):
            raise ContractError("pure-share key is invalid or duplicated")
        seen.add(key)
        revisions = source_rows.get(key, [])
        matching = [
            source for source in revisions
            if source.get("record_id") == row.get("source_record_id")
        ]
        if (len(matching) != 1
                or not _missing(matching[0].get("cash_div"))
                or not _missing(matching[0].get("cash_div_tax"))
                or float(matching[0].get("stk_div") or 0)
                != float(row.get("source_stock_div_per_share") or 0)
                or str(matching[0].get("imp_ann_date"))
                != str(row.get("issuer_notice_date_from_source"))):
            raise ContractError("pure-share source record differs from its audit")
        source_path = Path(row["document_path"])
        suffix = source_path.suffix.lower() or ".bin"
        relative = f"sources/pure-share/{instrument}-{ex_date}{suffix}"
        _copy_document(
            source_path, row["document_sha256"], sources_root, relative,
            "pure-share",
        )
        decisions.append({
            "instrument": instrument,
            "ex_date": ex_date,
            "source_record_id": row["source_record_id"],
            "expected_cash_div_after_tax_per_share": 0,
            "expected_stock_div_per_share": float(row["source_stock_div_per_share"]),
            "issuer_notice_date": row["issuer_notice_date_from_source"],
            "source_document_path": relative,
            "source_document_sha256": row["document_sha256"],
        })
    return sorted(decisions, key=lambda row: (row["ex_date"], row["instrument"]))


def _find_cross_document(report_root: Path, url: str) -> Path:
    announcement_id = PurePosixPath(urlparse(url).path).stem
    matches = sorted(report_root.glob(f"sources/**/*{announcement_id}*.pdf"))
    if len(matches) != 1 or matches[0].is_symlink():
        raise ContractError("cross-announcement issuer PDF is missing or ambiguous")
    return matches[0]


def _cross_decisions(
    source_rows: dict[tuple[str, str], list[dict]],
    report: dict[str, Any],
    report_root: Path,
    sources_root: Path,
    start: str,
    end: str,
) -> list[dict[str, Any]]:
    if (report.get("kind") != "cross_announcement_fiscal_plan_issuer_diagnostic"
            or not isinstance(report.get("rows"), list)):
        raise ContractError("cross-announcement report lineage is invalid")
    decisions = []
    seen = set()
    for row in report["rows"]:
        instrument, ex_date = row.get("instrument"), row.get("ex_date")
        if not start <= str(ex_date) <= end:
            continue
        key = (instrument, ex_date)
        if _CODE.fullmatch(str(instrument)) is None or key in seen:
            raise ContractError("cross-announcement key is invalid or duplicated")
        seen.add(key)
        revisions = source_rows.get(key, [])
        actual_ids = sorted(str(source["record_id"]) for source in revisions)
        source_ids = sorted(str(source["record_id"]) for source in row["source_records"])
        if actual_ids != source_ids:
            raise ContractError("cross-announcement source ids differ from governed events")
        disposition = row["diagnostic_disposition"]
        if disposition == "sum_distinct":
            included = source_ids
            kind = "sum_source_components"
        elif disposition in {"select_latest_aggregate", "select_latest_duplicate"}:
            latest = max(source["announcement_date"] for source in row["source_records"])
            included = sorted(
                str(source["record_id"]) for source in row["source_records"]
                if source["announcement_date"] == latest
            )
            kind = "issuer_total"
        elif disposition == "issuer_override_required":
            included = source_ids
            kind = "issuer_total"
        else:
            raise ContractError("cross-announcement disposition is unsupported")
        source_path = _find_cross_document(report_root, row["issuer_pdf_url"])
        relative = f"sources/cross-announcement/{instrument}-{ex_date}.pdf"
        _copy_document(
            source_path, row["issuer_pdf_sha256"], sources_root, relative,
            "cross-announcement",
        )
        decisions.append({
            "instrument": instrument,
            "ex_date": ex_date,
            "resolution_kind": kind,
            "source_record_ids": source_ids,
            "included_record_ids": included,
            "expected_cash_div_after_tax_per_share": float(
                row["issuer_holder_cash_per_share"]
            ),
            "expected_stock_div_per_share": float(row["issuer_stock_div_per_share"]),
            "issuer_notice_date": row["issuer_notice_date"],
            "source_document_path": relative,
            "source_document_sha256": row["issuer_pdf_sha256"],
        })
    return sorted(decisions, key=lambda row: (row["ex_date"], row["instrument"]))


def _exclusions(rights_report: dict[str, Any]) -> list[dict[str, str]]:
    if (rights_report.get("kind") != "annual_rights_complete_coverage_audit"
            or rights_report.get("complete_window_rights_coverage_verified") is not True
            or rights_report.get("issuer_result_notice_coverage_verified") is not True
            or not isinstance(rights_report.get("official_events"), list)):
        raise ContractError("complete rights-issue report lineage is invalid")
    return [
        {
            "instrument": row["instrument"],
            "reason": "complete official annual rights-issue table exclusion",
        }
        for row in rights_report["official_events"]
    ]


def build_review(
    *,
    dividend_root: Path,
    report_root: Path,
    output_directory: Path,
    window_start: str,
    window_end: str,
) -> dict[str, Any]:
    reports = {
        name: _read_json(report_root / filename, digest, name)
        for name, filename, digest in (
            ("restructurings", "history-annual-pure-share-issuer-v2-20261122.json",
             REPORT_SHA256["restructurings"]),
            ("mixed", "history-annual-mixed-restructuring-002021-20261123.json",
             REPORT_SHA256["mixed"]),
            ("pure_share", "history-annual-pure-share-economic-triage-20261123.json",
             REPORT_SHA256["pure_share"]),
            ("cross_announcement", "history-cross-announcement-issuer-audit-20261126.json",
             REPORT_SHA256["cross_announcement"]),
            ("rights", "history-annual-rights-complete-coverage-v2-20261128.json",
             REPORT_SHA256["rights"]),
        )
    }
    if output_directory.exists():
        raise ContractError("annual corporate-action review already exists")
    output_directory.parent.mkdir(parents=True, exist_ok=True)
    staging = output_directory.parent / f".{output_directory.name}-staging-{uuid.uuid4().hex}"
    sources_root = staging
    staging.mkdir()
    try:
        source_rows = _source_rows(dividend_root, window_start, window_end)
        special = _special_decisions(
            source_rows, reports["restructurings"], reports["mixed"], sources_root,
            window_start, window_end,
        )
        pure_share = _pure_share_decisions(
            source_rows, reports["pure_share"], sources_root, window_start, window_end
        )
        cross = _cross_decisions(
            source_rows, reports["cross_announcement"], report_root, sources_root,
            window_start, window_end,
        )
        exclusions = _exclusions(reports["rights"])
        review = {
            "review_version": 5,
            "window_start": window_start,
            "window_end": window_end,
            "coverage_complete": True,
            "source_approval_ref": (
                f"annual-rights-complete:{REPORT_SHA256['rights']}"
            ),
            "exclusions": exclusions,
            "dividend_coverage_complete": True,
            "dividend_source_approval_ref": (
                f"annual-dividend-source-audit:{DIVIDEND_SOURCE_AUDIT_SHA256}"
            ),
            "special_action_coverage_complete": True,
            "special_source_approval_ref": (
                f"restructurings:{REPORT_SHA256['restructurings']};"
                f"mixed:{REPORT_SHA256['mixed']}"
            ),
            "special_exclusions": special,
            "same_day_resolutions": [],
            "pure_share_zero_cash_resolutions": pure_share,
            "account_class": "domestic_individual_ordinary_a_share",
            "cross_announcement_resolutions": cross,
        }
        validate_contract("corporate_action_review.v5.json", review)
        review_bytes = (json.dumps(
            review, ensure_ascii=False, sort_keys=True, indent=2
        ) + "\n").encode()
        with (staging / "review.json").open("xb") as output:
            output.write(review_bytes)
        os.rename(staging, output_directory)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {
        "review_path": str(output_directory / "review.json"),
        "review_sha256": hashlib.sha256(review_bytes).hexdigest(),
        "special_exclusions": len(special),
        "pure_share_zero_cash": len(pure_share),
        "cross_announcement": len(cross),
        "rights_exclusions": len(exclusions),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dividend-root", type=Path, required=True)
    parser.add_argument("--report-root", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    result = build_review(
        dividend_root=args.dividend_root,
        report_root=args.report_root,
        output_directory=args.out_dir,
        window_start=args.start.isoformat(),
        window_end=args.end.isoformat(),
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
