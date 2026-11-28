#!/usr/bin/env python3
"""Compile every reviewed annual A-share dividend into tax-review v1.

Regular events use the checksum-pinned issuer PDF selected by the v9 notice
audit; nine index misses use the supplement, two ambiguous notices use their
paired corrections, 55 pure-stock events use zero cash, and three in-scope
cross-announcement events use their issuer totals. The output is a diagnostic
review bundle, not independent approval or proof of historical 09:00 timing.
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
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pandas as pd

from uq.backtest.corporate_actions import ACTION_EVENT_COLUMNS
from uq.backtest.dividend_tax_review import load_domestic_individual_tax_review
from uq.contracts.dividend_events import DividendEventStore
from uq.contracts.gate_contracts import sha256_json, validate_contract
from uq.errors import ContractError
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore

try:
    from scripts.build_annual_corporate_action_review import _find_cross_document
except ModuleNotFoundError:
    from build_annual_corporate_action_review import _find_cross_document


REPORT_SHA256 = {
    "discovery": "36f4b631b2dfb207eff86b168ba2aa5dad563c20356aa7e045a879ed686968c7",
    "capture": "41d99bef99ced1a576960d89cf7ff2b54fd687606fa930e30891f19ede84f3c9",
    "supplement": "2b3e207d12af6d4f91b7d9822f0262a2f0deba995fe81938f7feb0408eb39923",
    "correction": "8f53f93beb926f08b9b81b7be5215d50993dd1a44ac7b85c5593e0d81bb54f98",
    "triage": "9c9efc6e043f8fe1156ac3bc998290ab0fa092d3c6a59377cb3d9e43240fac76",
    "cross": "5da17e5d627d07c8c25d27e59623f9e0a7ca0d8fc61d862fed74b32370358da3",
}


def _read_json(path: Path, expected: str, label: str) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError(f"{label} is unavailable or malformed") from exc
    if hashlib.sha256(raw).hexdigest() != expected or not isinstance(value, dict):
        raise ContractError(f"{label} checksum or shape mismatch")
    return value


def _file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ContractError("tax-review issuer document is unavailable") from exc


def _link_source(source: Path, expected: str, destination: Path) -> None:
    if source.is_symlink() or not source.is_file() or _file_digest(source) != expected:
        raise ContractError("tax-review issuer source identity is invalid")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
    except OSError:
        shutil.copyfile(source, destination)
    if destination.is_symlink() or _file_digest(destination) != expected:
        raise ContractError("tax-review issuer document copy is invalid")


def _missing(value: Any) -> bool:
    return value is None or value == "" or bool(pd.isna(value))


def _nonnegative_decimal(value: Any, label: str) -> Decimal:
    if type(value) is bool:
        raise ContractError(f"{label} must be a non-negative finite number")
    try:
        result = Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise ContractError(f"{label} must be a non-negative finite number") from exc
    if not result.is_finite() or result < 0:
        raise ContractError(f"{label} must be a non-negative finite number")
    return result


def _source_events(dividend_root: Path) -> dict[str, dict[str, Any]]:
    store = DividendEventStore(dividend_root)
    result = {}
    for announcement in store.list_partitions():
        events = store.read_events(announcement)
        if events.empty:
            continue
        implemented = events.loc[events["div_proc"].astype(str) == "实施"]
        for row in implemented.to_dict(orient="records"):
            record_id = str(row["record_id"])
            if record_id in result:
                raise ContractError("duplicate implemented dividend record id")
            result[record_id] = row
    return result


def _additional_issuer_notices(
    path: Path | None, expected_sha256: str | None, report_root: Path,
) -> dict[tuple[str, str], dict[str, Any]]:
    if (path is None) != (expected_sha256 is None):
        raise ContractError(
            "additional issuer notices path and checksum must be supplied together"
        )
    if path is None:
        return {}
    assert expected_sha256 is not None
    document = _read_json(path, expected_sha256, "additional issuer notices")
    if (
        document.get("record_version") != 1
        or document.get("kind") != "annual_tax_issuer_supplement"
        or not isinstance(document.get("entries"), list)
    ):
        raise ContractError("additional issuer notice report has invalid identity")
    output = {}
    for entry in document["entries"]:
        if not isinstance(entry, dict):
            raise ContractError("additional issuer notice entry is malformed")
        instrument = entry.get("instrument")
        ex_date = entry.get("ex_date")
        record_id = entry.get("source_record_id")
        notice_id = entry.get("announcement_id")
        source_url = entry.get("source_url")
        relative = entry.get("source_document_path")
        digest = entry.get("source_document_sha256")
        key = (instrument, ex_date)
        if (
            not isinstance(instrument, str)
            or re.fullmatch(r"[0-9]{6}\.(?:XSHG|XSHE|XBSE)", instrument) is None
            or not isinstance(ex_date, str)
            or not isinstance(record_id, str)
            or re.fullmatch(r"[0-9a-f]{64}", record_id) is None
            or not isinstance(notice_id, str)
            or not notice_id.isdigit()
            or not isinstance(source_url, str)
            or not isinstance(relative, str)
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or key in output
        ):
            raise ContractError("additional issuer notice identity is invalid or duplicated")
        try:
            if date.fromisoformat(ex_date).isoformat() != ex_date:
                raise ValueError
            issuer_date = date.fromisoformat(entry["issuer_notice_date"]).isoformat()
            implementation_date = date.fromisoformat(
                entry["implementation_announcement_date"]
            ).isoformat()
        except (KeyError, TypeError, ValueError) as exc:
            raise ContractError("additional issuer notice dates are invalid") from exc
        url = urlsplit(source_url)
        if (
            url.scheme != "https"
            or url.netloc != "static.cninfo.com.cn"
            or not url.path.startswith("/finalpage/")
            or url.query
            or url.fragment
            or notice_id not in url.path
        ):
            raise ContractError("additional issuer notice URL is invalid")
        relative_path = Path(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise ContractError("additional issuer notice document path is unsafe")
        source = report_root / relative_path
        if source.is_symlink() or not source.is_file():
            raise ContractError("additional issuer notice document is unavailable")
        output[key] = {
            **entry,
            "issuer_notice_date": issuer_date,
            "implementation_announcement_date": implementation_date,
            "source_path": source,
        }
    return output


def build_tax_review(
    *,
    market_root: Path,
    report_root: Path,
    dividend_root: Path,
    panel_generation_id: str,
    panel_checksum_sha256: str,
    output_directory: Path,
    window_start: str,
    window_end: str,
    additional_issuer_notices_path: Path | None = None,
    additional_issuer_notices_sha256: str | None = None,
) -> dict[str, Any]:
    panel = BacktestMarketDatasetStore(market_root).read_frame(
        panel_generation_id,
        panel_checksum_sha256,
        dataset_type="corporate_action_events",
        required_columns=set(ACTION_EVENT_COLUMNS),
    )
    dividends = panel.loc[panel["event_type"].eq("dividend")].copy()
    if dividends["event_id"].duplicated().any():
        raise ContractError("tax-review panel contains duplicate dividend events")

    reports = {
        name: _read_json(report_root / filename, digest, name)
        for name, filename, digest in (
            ("discovery", "issuer-notice-discovery-20261126/"
             "issuer-notice-discovery-annual-v9-implementation-notice-excluded.json",
             REPORT_SHA256["discovery"]),
            ("capture", "issuer-notice-capture-20261126/"
             "capture-annual-v9-final-complete.json",
             REPORT_SHA256["capture"]),
            ("supplement", "issuer-notice-gap-supplement-20261127/"
             "supplement-report-v4-v9-bound.json",
             REPORT_SHA256["supplement"]),
            ("correction", "issuer-notice-multiple-audit-20261127/"
             "correction-report-v1.json",
             REPORT_SHA256["correction"]),
            ("triage", "history-annual-pure-share-economic-triage-20261123.json",
             REPORT_SHA256["triage"]),
            ("cross", "history-cross-announcement-issuer-audit-20261126.json",
             REPORT_SHA256["cross"]),
        )
    }
    discovery = {(row["instrument"], row["ex_date"]): row
                 for row in reports["discovery"]["results"]}
    capture = {(row["instrument"], row["ex_date"]): row
               for row in reports["capture"]["results"]
               if row.get("status") == "captured"}
    supplement = {(row["instrument"], row["ex_date"]): row
                  for row in reports["supplement"]["entries"]}
    correction = {(row["instrument"], row["ex_date"]): row
                  for row in reports["correction"]["checked"]}
    triage = {(row["instrument"], row["ex_date"]): row
              for row in reports["triage"]["rows"]}
    cross = {(row["instrument"], row["ex_date"]): row
             for row in reports["cross"]["rows"]}
    source_events = _source_events(dividend_root)
    additional = _additional_issuer_notices(
        additional_issuer_notices_path,
        additional_issuer_notices_sha256,
        report_root,
    )
    if set(additional) & (set(discovery) | set(capture)):
        raise ContractError(
            "additional issuer notice overlaps the primary discovery/capture report"
        )
    panel_keys = set(zip(dividends["instrument"], dividends["ex_date"]))
    if not set(additional).issubset(panel_keys):
        raise ContractError("additional issuer notice lies outside the tax event panel")

    if output_directory.exists():
        raise ContractError("annual tax review already exists")
    output_directory.parent.mkdir(parents=True, exist_ok=True)
    staging = output_directory.parent / f".{output_directory.name}-staging-{uuid.uuid4().hex}"
    staging.mkdir()
    decisions = []
    try:
        for event in dividends.sort_values(["instrument", "ex_date"]).to_dict(orient="records"):
            instrument = str(event["instrument"])
            ex_date = str(event["ex_date"])
            key = (instrument, ex_date)
            reason = str(event["reason"])
            gross = Decimal(0)
            bonus = Decimal(0)
            issuer_date = str(event["implementation_announcement_date"])
            supplemental = additional.get(key)
            if supplemental is not None:
                if reason.startswith("reviewed_"):
                    raise ContractError(
                        "additional issuer notice conflicts with a reviewed special decision"
                    )
                record_id = str(event["event_id"])
                if (
                    supplemental["source_record_id"] != record_id
                    or supplemental["implementation_announcement_date"] != issuer_date
                    or record_id not in source_events
                ):
                    raise ContractError(
                        "additional issuer notice source record or date differs"
                    )
                gross = _nonnegative_decimal(
                    supplemental.get("gross_cash_per_share"),
                    "additional issuer gross cash",
                )
                bonus = _nonnegative_decimal(
                    supplemental.get("bonus_shares_per_share"),
                    "additional issuer bonus shares",
                )
                issuer_date = supplemental["issuer_notice_date"]
                source = supplemental["source_path"]
                source_digest = supplemental["source_document_sha256"]
            elif reason == "reviewed_pure_share_zero_cash":
                audited = triage[key]
                if audited["source_record_id"] != source_events[
                    str(audited["source_record_id"])
                ]["record_id"]:
                    raise ContractError("pure-share tax source differs")
                source = Path(audited["document_path"])
                source_digest = audited["document_sha256"]
            elif reason.startswith("reviewed_cross_announcement_"):
                audited = cross[key]
                gross = Decimal(str(audited["issuer_holder_cash_per_share"]))
                bonus = Decimal(str(audited["issuer_stock_div_per_share"]))
                issuer_date = audited["issuer_notice_date"]
                source = _find_cross_document(report_root, audited["issuer_pdf_url"])
                source_digest = audited["issuer_pdf_sha256"]
            else:
                record_id = str(event["event_id"])
                source_event = source_events.get(record_id)
                if source_event is None:
                    raise ContractError("tax-review source event is missing")
                status = discovery[key]["status"]
                if status == "single_candidate":
                    captured = capture[key]
                    if captured.get("source_record_ids") != [record_id]:
                        raise ContractError("single-candidate capture source id differs")
                    source = report_root / "issuer-notice-capture-20261126/pdf" / captured["pdf"]["file"]
                    source_digest = captured["pdf"]["sha256"]
                elif status == "no_exact_candidate":
                    audited = supplement[key]
                    if audited["source_record_id"] != record_id:
                        raise ContractError("supplement source id differs")
                    gross = Decimal(str(audited["gross_cash_per_share"]))
                    source = (
                        report_root / "issuer-notice-gap-supplement-20261127/pdfs"
                        / f"{instrument}.pdf"
                    )
                    source_digest = audited["pdf_sha256"]
                elif status == "multiple_candidates":
                    audited = correction[key]
                    if audited["record_id"] != record_id:
                        raise ContractError("correction source id differs")
                    gross = Decimal(str(audited["gross_cash_per_share"]))
                    source = (
                        report_root / "issuer-notice-multiple-audit-20261127/pdfs"
                        / f"{instrument}-{audited['original']['announcement_id']}.pdf"
                    )
                    source_digest = audited["original"]["sha256"]
                else:
                    raise ContractError("in-scope event lacks a reviewed issuer candidate")
                if gross == 0:
                    gross = (
                        Decimal(0) if _missing(source_event.get("cash_div_tax"))
                        else Decimal(str(source_event["cash_div_tax"]))
                    )
                bonus_rate = source_event.get("stk_bo_rate")
                bonus = Decimal(0) if _missing(bonus_rate) else Decimal(str(bonus_rate))
            after_tax = Decimal(str(event["cash_div_after_tax"]))
            stock_total = Decimal(str(event["stock_div_per_share"]))
            if (gross < after_tax or bonus < 0 or bonus > stock_total
                    or (bonus > 0 and reason.startswith("reviewed_pure_share_"))):
                raise ContractError("tax-review amounts differ from the event panel")
            face = Decimal(1) if bonus > 0 else Decimal(0)
            suffix = source.suffix.lower() or ".bin"
            relative = f"documents/{event['event_id']}{suffix}"
            _link_source(source, source_digest, staging / relative)
            decisions.append({
                "event_id": event["event_id"],
                "instrument": instrument,
                "record_date": event["record_date"],
                "ex_date": ex_date,
                "gross_cash_per_share": float(gross),
                "bonus_shares_per_share": float(bonus),
                "bonus_face_value_cny": float(face),
                "issuer_notice_date": issuer_date,
                "source_document_path": relative,
                "source_document_sha256": source_digest,
            })
        review = {
            "review_version": 1,
            "account_class": "domestic_individual_ordinary_a_share",
            "window_start": window_start,
            "window_end": window_end,
            "event_panel_generation_id": panel_generation_id,
            "event_panel_checksum_sha256": panel_checksum_sha256,
            "source_approval_ref": "annual-corpus-mechanical-tax-input-review",
            "decisions": decisions,
        }
        validate_contract("corporate_action_tax_review.v1.json", review)
        review_bytes = (json.dumps(
            review, ensure_ascii=False, sort_keys=True, indent=2
        ) + "\n").encode()
        with (staging / "review.json").open("xb") as output:
            output.write(review_bytes)
        os.rename(staging, output_directory)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    review_path = output_directory / "review.json"
    readback = load_domestic_individual_tax_review(market_root, review_path)
    if set(readback["events"]) != set(dividends["event_id"]):
        raise ContractError("tax-review readback does not cover the panel")
    return {
        "review_path": str(review_path),
        "review_sha256": hashlib.sha256(review_path.read_bytes()).hexdigest(),
        "review_digest_sha256": readback["review_sha256"],
        "event_count": len(decisions),
        "positive_cash_events": sum(
            Decimal(str(row["gross_cash_per_share"])) > 0 for row in decisions
        ),
        "positive_bonus_events": sum(
            Decimal(str(row["bonus_shares_per_share"])) > 0 for row in decisions
        ),
        "additional_issuer_notice_count": len(additional),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market-root", type=Path, required=True)
    parser.add_argument("--report-root", type=Path, required=True)
    parser.add_argument("--dividend-root", type=Path, required=True)
    parser.add_argument("--panel-generation-id", required=True)
    parser.add_argument("--panel-checksum-sha256", required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--additional-issuer-notices-json", type=Path)
    parser.add_argument("--additional-issuer-notices-sha256")
    args = parser.parse_args(argv)
    result = build_tax_review(
        market_root=args.market_root,
        report_root=args.report_root,
        dividend_root=args.dividend_root,
        panel_generation_id=args.panel_generation_id,
        panel_checksum_sha256=args.panel_checksum_sha256,
        output_directory=args.out_dir,
        window_start=args.start.isoformat(),
        window_end=args.end.isoformat(),
        additional_issuer_notices_path=args.additional_issuer_notices_json,
        additional_issuer_notices_sha256=args.additional_issuer_notices_sha256,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
