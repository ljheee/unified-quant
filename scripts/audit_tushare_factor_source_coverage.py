#!/usr/bin/env python3
"""Audit exact-date factor-source snapshots against a saved independent calendar.

This is retrospective raw-source evidence. It never upgrades a fetched response
to a historical provider vintage or a production PIT factor panel.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

import pandas as pd

from uq.adapters.eastmoney import parse_index_kline_sessions
from uq.contracts.gate_contracts import sha256_json
from uq.contracts.index_membership import IndexMembershipStore
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


_DATASETS = ("daily", "daily_basic", "moneyflow", "top_list")
_REQUIRED_FACTOR_FIELDS = {
    "daily": {"open", "high", "low", "close", "pre_close", "vol", "amount"},
    "daily_basic": {"pe_ttm", "pb", "ps_ttm", "dv_ttm", "turnover_rate_f",
                    "volume_ratio", "total_mv"},
    "moneyflow": {"net_mf_amount", "buy_lg_amount", "buy_elg_amount",
                  "sell_lg_amount", "sell_elg_amount"},
    "top_list": {"reason"},
    "suspend_d": {"suspend_type"},
    "stk_limit": {"pre_close", "up_limit", "down_limit"},
    "adj_factor": {"adj_factor"},
}
_DAILY_QUERY_FIELDS = {"ts_code", "trade_date", "open", "high", "low", "close",
                       "pre_close", "vol", "amount"}


def _load(path: Path) -> tuple[dict[str, Any], str]:
    try:
        raw = path.read_bytes()
        document = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ContractError(f"source audit input is unreadable: {path}") from exc
    if not isinstance(document, dict):
        raise ContractError(f"source audit input is not an object: {path}")
    return document, sha256(raw).hexdigest()


def _calendar_days(path: Path, daily_sha: str, year: int) -> tuple[list[str], dict[str, str]]:
    record, record_sha = _load(path)
    generation = record.get("generation_id")
    if (
        record.get("kind") != "trading_grade_daily_history_validation"
        or record.get("year") != year
        or record.get("source_summary_sha256") != daily_sha
        or generation != sha256_json({k: v for k, v in record.items() if k != "generation_id"})
    ):
        raise ContractError("daily calendar validation report identity or source binding mismatches")
    payload_path = Path(record.get("calendar_payload_path", ""))
    try:
        raw = payload_path.read_bytes()
        payload = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ContractError("independent calendar payload is unreadable") from exc
    if sha256(raw).hexdigest() != record.get("calendar_payload_sha256"):
        raise ContractError("independent calendar payload checksum mismatches")
    days = sorted(day.isoformat() for day in parse_index_kline_sessions(payload) if day.year == year)
    if not days or days != record.get("session_dates"):
        raise ContractError("independent calendar sessions mismatch the validation report")
    return days, {"path": str(path), "sha256": record_sha,
                  "generation_id": generation, "payload_sha256": record["calendar_payload_sha256"]}


def _fetch_rows(
    path: Path, dataset: str, expected_days: list[str],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    document, checksum = _load(path)
    rows = document.get("results")
    if (
        document.get("kind") != "tushare_dependency_fetch"
        or document.get("endpoint") != dataset
        or document.get("status") not in {"published", "already_present"}
        or not isinstance(rows, list)
        or document.get("query_count") != len(rows)
    ):
        raise ContractError(f"{dataset} fetch report is incomplete or mismatched")
    if any(not isinstance(row, dict) or not isinstance(row.get("query"), dict) for row in rows):
        raise ContractError(f"{dataset} fetch report has malformed query entries")
    days = [row["query"].get("trade_date") for row in rows]
    if days != [day.replace("-", "") for day in expected_days]:
        raise ContractError(f"{dataset} fetch report does not cover the independent calendar")
    for row in rows:
        query = row["query"]
        if dataset == "daily":
            fields = query.get("fields")
            if (
                set(query) != {"trade_date", "fields"}
                or not isinstance(fields, str)
                or not _DAILY_QUERY_FIELDS <= {value.strip() for value in fields.split(",")}
            ):
                raise ContractError("daily fetch report is not a whole-market OHLCV query")
        elif dataset == "suspend_d":
            if query != {"trade_date": query["trade_date"], "suspend_type": "S"}:
                raise ContractError("suspend_d fetch report is not a whole-market suspension query")
        elif dataset == "stk_limit":
            fields = query.get("fields")
            if (
                set(query) != {"trade_date", "fields"}
                or not isinstance(fields, str)
                or not {"ts_code", "trade_date", "pre_close", "up_limit", "down_limit"}
                <= {value.strip() for value in fields.split(",")}
            ):
                raise ContractError("stk_limit fetch report is not a whole-market reference query")
        elif query != {"trade_date": row["query"]["trade_date"]}:
            raise ContractError(f"{dataset} fetch report is not a whole-market date query")
        if row.get("status") not in {"published", "already_present"}:
            raise ContractError(f"{dataset} fetch report has an incomplete query")
    if document.get("row_count") != sum(row.get("row_count", -1) for row in rows):
        raise ContractError(f"{dataset} fetch report row total mismatches its entries")
    return rows, {"path": str(path), "sha256": checksum}


def _snapshot(
    store: TushareDependencyStore, dataset: str, row: dict[str, Any], day: str,
) -> pd.DataFrame:
    manifest, frame = store.read_frame(row["generation_id"], dataset=dataset)
    if (
        manifest["query"] != row["query"]
        or manifest["row_count"] != row["row_count"]
        or manifest["data_artifact"]["checksum_sha256"] != row["data_checksum_sha256"]
    ):
        raise ContractError(f"{dataset} fetch report no longer matches its owning snapshot on {day}")
    if {"ts_code", "trade_date"} - set(frame) or _REQUIRED_FACTOR_FIELDS.get(dataset, set()) - set(frame):
        raise ContractError(f"{dataset} snapshot lacks factor-source fields on {day}")
    if not frame.empty and set(frame["trade_date"].astype(str)) != {day.replace("-", "")}:
        raise ContractError(f"{dataset} snapshot contains another session on {day}")
    if dataset not in {"top_list", "suspend_d"} and frame.empty:
        raise ContractError(f"{dataset} snapshot is empty on {day}")
    if dataset == "suspend_d" and not frame.empty and set(frame["suspend_type"].astype(str)) != {"S"}:
        raise ContractError(f"suspend_d snapshot contains another status on {day}")
    if any(not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", str(code)) for code in frame["ts_code"]):
        raise ContractError(f"{dataset} snapshot has invalid security codes on {day}")
    if dataset != "top_list" and frame["ts_code"].astype(str).duplicated().any():
        raise ContractError(f"{dataset} snapshot has duplicate security keys on {day}")
    return frame


def _delisting_dates(
    store: TushareDependencyStore, path: Path,
) -> tuple[dict[str, date], dict[str, str], list[str]]:
    document, checksum = _load(path)
    rows = document.get("results")
    if (
        document.get("kind") != "tushare_dependency_fetch"
        or document.get("endpoint") != "stock_basic"
        or document.get("status") not in {"published", "already_present"}
        or document.get("query_count") != 1
        or not isinstance(rows, list) or len(rows) != 1
        or not isinstance(rows[0], dict)
    ):
        raise ContractError("delisting fetch report is incomplete or mismatched")
    row = rows[0]
    query = row.get("query")
    if (
        not isinstance(query, dict)
        or set(query) != {"list_status", "fields"}
        or query.get("list_status") != "D"
        or not isinstance(query.get("fields"), str)
        or not {"ts_code", "list_status", "list_date", "delist_date"}
        <= {field.strip() for field in query["fields"].split(",")}
        or row.get("status") not in {"published", "already_present"}
        or row.get("row_count") != document.get("row_count")
    ):
        raise ContractError("delisting fetch report is not a whole-market D query")
    manifest, frame = store.read_frame(row["generation_id"], dataset="stock_basic")
    if (
        manifest["query"] != query or manifest["row_count"] != row["row_count"]
        or manifest["data_artifact"]["checksum_sha256"] != row["data_checksum_sha256"]
        or frame.empty
        or {"ts_code", "list_status", "list_date", "delist_date"} - set(frame)
        or frame["ts_code"].astype(str).duplicated().any()
        or set(frame["list_status"].astype(str)) != {"D"}
    ):
        raise ContractError("delisting snapshot does not match its source report")
    delistings: dict[str, date] = {}
    excluded_non_a_share_codes: list[str] = []
    for record in frame.itertuples(index=False):
        code = str(record.ts_code)
        if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code):
            if re.fullmatch(r"T[0-9]{6}\.SH", code):
                excluded_non_a_share_codes.append(code)
                continue
            raise ContractError(f"invalid delisting security code: {code}")
        try:
            listed = date.fromisoformat(str(record.list_date))
            delisted = date.fromisoformat(str(record.delist_date))
        except ValueError as exc:
            raise ContractError(f"invalid delisting date for {code}") from exc
        if delisted < listed:
            raise ContractError(f"delisting precedes listing for {code}")
        delistings[code] = delisted
    return delistings, {"path": str(path), "sha256": checksum,
                        "generation_id": manifest["generation_id"]}, excluded_non_a_share_codes


def build_report(
    *, source_root: Path, year: int, daily_report: Path, daily_basic_report: Path,
    moneyflow_report: Path, top_list_report: Path, calendar_validation: Path,
    membership_root: Path | None = None, universe_id: str | None = None,
    suspend_d_report: Path | None = None,
    delistings_report: Path | None = None,
    stk_limit_report: Path | None = None,
    adj_factor_report: Path | None = None,
) -> dict[str, Any]:
    if year < 1990 or year > date.today().year:
        raise ContractError("source audit year is outside the supported historical range")
    if (membership_root is None) != (universe_id is None):
        raise ContractError("membership coverage requires both membership root and universe id")
    if suspend_d_report is not None and membership_root is None:
        raise ContractError("suspension reconciliation requires membership coverage")
    if delistings_report is not None and suspend_d_report is None:
        raise ContractError("delisting reconciliation requires suspension reconciliation")
    if stk_limit_report is not None and delistings_report is None:
        raise ContractError("reference comparison requires delisting reconciliation")
    if adj_factor_report is not None and stk_limit_report is None:
        raise ContractError("adjustment coverage requires execution reference comparison")
    paths = {
        "daily": daily_report, "daily_basic": daily_basic_report,
        "moneyflow": moneyflow_report, "top_list": top_list_report,
    }
    store = TushareDependencyStore(source_root)
    delistings: dict[str, date] = {}
    delisting_binding: dict[str, str] | None = None
    excluded_non_a_share_codes: list[str] = []
    if delistings_report is not None:
        delistings, delisting_binding, excluded_non_a_share_codes = _delisting_dates(
            store, delistings_report,
        )
    daily_document, daily_sha = _load(daily_report)
    if daily_document.get("endpoint") != "daily":
        raise ContractError("daily fetch report endpoint mismatches")
    days, calendar_binding = _calendar_days(calendar_validation, daily_sha, year)
    source_rows: dict[str, list[dict[str, Any]]] = {}
    bindings: dict[str, dict[str, str]] = {}
    for dataset in _DATASETS:
        source_rows[dataset], bindings[dataset] = _fetch_rows(paths[dataset], dataset, days)
    if suspend_d_report is not None:
        source_rows["suspend_d"], bindings["suspend_d"] = _fetch_rows(
            suspend_d_report, "suspend_d", days,
        )
    if stk_limit_report is not None:
        source_rows["stk_limit"], bindings["stk_limit"] = _fetch_rows(
            stk_limit_report, "stk_limit", days,
        )
    if adj_factor_report is not None:
        source_rows["adj_factor"], bindings["adj_factor"] = _fetch_rows(
            adj_factor_report, "adj_factor", days,
        )
    summary = {
        dataset: {"rows": 0, "empty_days": 0, "duplicate_code_days": 0,
                  "missing_vs_daily": 0, "missing_by_suffix": Counter(), "extra_vs_daily": 0}
        for dataset in _DATASETS
    }
    daily_coverage: list[dict[str, Any]] = []
    blank_reasons = 0
    membership_store = IndexMembershipStore(membership_root) if membership_root is not None else None
    membership_snapshots: dict[str, dict[str, Any]] = {}
    member_days = 0
    member_without_daily = 0
    missing_member_by_suffix: Counter[str] = Counter()
    suspension_rows = 0
    matched_suspension_days = 0
    unmatched_suspension_days = 0
    delisted_gap_days = 0
    unexplained_gap_days = 0
    reference_rows = 0
    daily_without_reference: Counter[str] = Counter()
    reference_not_daily = 0
    active_member_without_reference = 0
    reference_compared = 0
    reference_uncomparable = 0
    reference_different = 0
    reference_placeholder_bands = 0
    adjustment_rows = 0
    daily_without_adjustment: Counter[str] = Counter()
    adjustment_not_daily = 0
    active_member_without_adjustment = 0
    invalid_adjustment_rows = 0
    for index, day in enumerate(days):
        frames = {
            dataset: _snapshot(store, dataset, source_rows[dataset][index], day)
            for dataset in _DATASETS
        }
        daily_codes = set(frames["daily"]["ts_code"].astype(str))
        record: dict[str, Any] = {"session_date": day, "rows": {}, "missing_vs_daily": {}}
        if membership_store is not None:
            snapshot_date, members = membership_store.as_of(universe_id, date.fromisoformat(day))
            snapshot = membership_store.read_manifest(universe_id, snapshot_date)
            if snapshot["pit_precision"] != "monthly_approximation":
                raise ContractError("membership precision is outside the audited monthly contract")
            member_codes = set()
            for instrument in members["instrument"].astype(str):
                code, separator, exchange = instrument.partition(".")
                suffix = {"XSHG": "SH", "XSHE": "SZ", "XBSE": "BJ"}.get(exchange)
                if not separator or suffix is None or not re.fullmatch(r"[0-9]{6}", code):
                    raise ContractError(f"invalid governed membership instrument: {instrument}")
                member_codes.add(f"{code}.{suffix}")
            if len(member_codes) != len(members):
                raise ContractError(f"duplicate governed membership instrument on {day}")
            missing_member_codes = sorted(member_codes - daily_codes)
            member_days += len(member_codes)
            member_without_daily += len(missing_member_codes)
            missing_member_by_suffix.update(code.rsplit(".", 1)[-1] for code in missing_member_codes)
            membership_snapshots[snapshot_date.isoformat()] = {
                "generation_id": snapshot["generation_id"],
                "visible_from": snapshot["visible_from"],
                "members_checksum_sha256": snapshot["members_artifact"]["checksum_sha256"],
                "source_fetched_at": snapshot["source_fetched_at"],
            }
            record["membership"] = {
                "snapshot_date": snapshot_date.isoformat(),
                "member_count": len(member_codes),
                "without_daily": missing_member_codes,
            }
            if suspend_d_report is not None:
                suspension = _snapshot(store, "suspend_d", source_rows["suspend_d"][index], day)
                suspended_codes = set(suspension["ts_code"].astype(str))
                matched = sorted(set(missing_member_codes) & suspended_codes)
                unmatched = sorted(set(missing_member_codes) - suspended_codes)
                suspension_rows += len(suspension)
                matched_suspension_days += len(matched)
                unmatched_suspension_days += len(unmatched)
                record["membership"]["same_day_suspension_matched"] = len(matched)
                record["membership"]["not_in_same_day_suspension"] = unmatched
                if delistings_report is not None:
                    session_date = date.fromisoformat(day)
                    delisted = sorted(code for code in unmatched
                                      if code in delistings and delistings[code] <= session_date)
                    unexplained = sorted(set(unmatched) - set(delisted))
                    delisted_gap_days += len(delisted)
                    unexplained_gap_days += len(unexplained)
                    record["membership"]["delisted_on_or_before_session"] = delisted
                    record["membership"]["unexplained_without_daily"] = unexplained
            if stk_limit_report is not None:
                reference = _snapshot(store, "stk_limit", source_rows["stk_limit"][index], day)
                reference_codes = set(reference["ts_code"].astype(str))
                absent = daily_codes - reference_codes
                active_absent = sorted((member_codes & daily_codes) - reference_codes)
                daily_without_reference.update(code.rsplit(".", 1)[-1] for code in absent)
                reference_not_daily += len(reference_codes - daily_codes)
                active_member_without_reference += len(active_absent)
                reference_rows += len(reference)
                daily_index = frames["daily"].set_index("ts_code")
                reference_index = reference.set_index("ts_code")
                common = sorted(daily_codes & reference_codes)
                daily_close = pd.to_numeric(daily_index.loc[common, "pre_close"], errors="coerce")
                reference_close = pd.to_numeric(reference_index.loc[common, "pre_close"], errors="coerce")
                comparable = daily_close.notna() & reference_close.notna()
                different = comparable & ((daily_close - reference_close).abs() > 0.005)
                reference_compared += int(comparable.sum())
                reference_uncomparable += int((~comparable).sum())
                reference_different += int(different.sum())
                up = pd.to_numeric(reference["up_limit"], errors="coerce")
                down = pd.to_numeric(reference["down_limit"], errors="coerce")
                placeholders = (up >= 99999.99) | (down <= 0)
                reference_placeholder_bands += int(placeholders.sum())
                record["stk_limit"] = {
                    "rows": len(reference),
                    "daily_without_reference_count": len(absent),
                    "active_members_without_reference": active_absent,
                    "comparable_pre_close": int(comparable.sum()),
                    "different_pre_close": sorted(str(code) for code in different[different].index),
                    "placeholder_band_rows": int(placeholders.sum()),
                }
            if adj_factor_report is not None:
                adjustment = _snapshot(store, "adj_factor", source_rows["adj_factor"][index], day)
                adjustment_codes = set(adjustment["ts_code"].astype(str))
                absent_factor = daily_codes - adjustment_codes
                active_absent_factor = sorted((member_codes & daily_codes) - adjustment_codes)
                daily_without_adjustment.update(
                    code.rsplit(".", 1)[-1] for code in absent_factor
                )
                adjustment_not_daily += len(adjustment_codes - daily_codes)
                active_member_without_adjustment += len(active_absent_factor)
                adjustment_rows += len(adjustment)
                factor_values = pd.to_numeric(adjustment["adj_factor"], errors="coerce")
                invalid_factor = factor_values.isna() | (factor_values <= 0)
                invalid_adjustment_rows += int(invalid_factor.sum())
                record["adj_factor"] = {
                    "rows": len(adjustment),
                    "daily_without_adjustment_count": len(absent_factor),
                    "active_members_without_adjustment": active_absent_factor,
                    "invalid_factor_rows": int(invalid_factor.sum()),
                }
        for dataset, frame in frames.items():
            codes = set(frame["ts_code"].astype(str))
            missing = daily_codes - codes
            aggregate = summary[dataset]
            aggregate["rows"] += len(frame)
            aggregate["empty_days"] += int(frame.empty)
            aggregate["duplicate_code_days"] += int(frame["ts_code"].astype(str).duplicated().any())
            aggregate["missing_vs_daily"] += len(missing)
            aggregate["missing_by_suffix"].update(code.rsplit(".", 1)[-1] for code in missing)
            aggregate["extra_vs_daily"] += len(codes - daily_codes)
            record["rows"][dataset] = len(frame)
            record["missing_vs_daily"][dataset] = len(missing)
        blank_reasons += sum(
            not isinstance(value, str) or not value.strip()
            for value in frames["top_list"]["reason"]
        )
        daily_coverage.append(record)
    for aggregate in summary.values():
        aggregate["missing_by_suffix"] = dict(sorted(aggregate["missing_by_suffix"].items()))
    # A security absent from a complete top_list response was not listed; this
    # is not the same coverage gap as a missing daily_basic or moneyflow row.
    summary["top_list"]["unlisted_daily_codes"] = summary["top_list"].pop("missing_vs_daily")
    summary["top_list"].pop("missing_by_suffix")
    for record in daily_coverage:
        record["unlisted_daily_codes"] = record["missing_vs_daily"].pop("top_list")
    report: dict[str, Any] = {
        "kind": "tushare_factor_source_coverage_audit", "record_version": 1,
        "year": year, "source_root": str(source_root),
        "calendar_binding": calendar_binding, "fetch_report_bindings": bindings,
        "session_count": len(days), "dataset_summary": summary,
        "blank_top_list_reasons": blank_reasons,
        "candidate_top_list_usable": summary["top_list"]["empty_days"] == 0 and blank_reasons == 0,
        "daily_coverage": daily_coverage,
        "historical_vintage_verified": False, "strict_pit_eligible": False,
    }
    if membership_store is not None:
        report["record_version"] = 2
        report["membership_coverage"] = {
            "membership_root": str(membership_root),
            "universe_id": universe_id,
            "pit_precision": "monthly_approximation",
            "member_security_days": member_days,
            "without_daily_security_days": member_without_daily,
            "without_daily_by_suffix": dict(sorted(missing_member_by_suffix.items())),
            "snapshots": dict(sorted(membership_snapshots.items())),
            "lifecycle_reconciled": False,
        }
    if suspend_d_report is not None:
        report["record_version"] = 3
        report["suspension_coverage"] = {
            "source_rows": suspension_rows,
            "member_bar_gap_matched_security_days": matched_suspension_days,
            "member_bar_gap_unmatched_security_days": unmatched_suspension_days,
            "all_member_bar_gaps_match_same_day_suspension": unmatched_suspension_days == 0,
        }
    if delistings_report is not None:
        report["record_version"] = 4
        report["delisting_coverage"] = {
            "source_binding": delisting_binding,
            "excluded_non_a_share_codes": excluded_non_a_share_codes,
            "member_bar_gap_delisted_security_days": delisted_gap_days,
            "member_bar_gap_unexplained_security_days": unexplained_gap_days,
            "all_member_bar_gaps_accounted_for": unexplained_gap_days == 0,
        }
    if stk_limit_report is not None:
        report["record_version"] = 5
        report["execution_reference_coverage"] = {
            "reference_rows": reference_rows,
            "daily_without_reference_by_suffix": dict(sorted(daily_without_reference.items())),
            "reference_not_daily_security_days": reference_not_daily,
            "active_member_without_reference_security_days": active_member_without_reference,
            "comparable_pre_close_security_days": reference_compared,
            "uncomparable_pre_close_security_days": reference_uncomparable,
            "different_pre_close_security_days": reference_different,
            "placeholder_band_rows": reference_placeholder_bands,
            "source_readiness_approved": False,
        }
    if adj_factor_report is not None:
        report["record_version"] = 6
        report["adjustment_coverage"] = {
            "rows": adjustment_rows,
            "daily_without_adjustment_by_suffix": dict(sorted(daily_without_adjustment.items())),
            "adjustment_not_daily_security_days": adjustment_not_daily,
            "active_member_without_adjustment_security_days": active_member_without_adjustment,
            "invalid_factor_rows": invalid_adjustment_rows,
            "source_readiness_approved": False,
        }
    report["generation_id"] = sha256_json(report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--daily-report", type=Path, required=True)
    parser.add_argument("--daily-basic-report", type=Path, required=True)
    parser.add_argument("--moneyflow-report", type=Path, required=True)
    parser.add_argument("--top-list-report", type=Path, required=True)
    parser.add_argument("--calendar-validation", type=Path, required=True)
    parser.add_argument("--membership-root", type=Path)
    parser.add_argument("--universe-id")
    parser.add_argument("--suspend-d-report", type=Path)
    parser.add_argument("--delistings-report", type=Path)
    parser.add_argument("--stk-limit-report", type=Path)
    parser.add_argument("--adj-factor-report", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.out.exists():
            raise ContractError("factor source audit output already exists")
        report = build_report(
            source_root=args.source_root, year=args.year, daily_report=args.daily_report,
            daily_basic_report=args.daily_basic_report, moneyflow_report=args.moneyflow_report,
            top_list_report=args.top_list_report, calendar_validation=args.calendar_validation,
            membership_root=args.membership_root, universe_id=args.universe_id,
            suspend_d_report=args.suspend_d_report,
            delistings_report=args.delistings_report,
            stk_limit_report=args.stk_limit_report,
            adj_factor_report=args.adj_factor_report,
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        staged_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=args.out.parent, prefix=".factor-source-audit-",
                                             suffix=".tmp", delete=False) as staged:
                staged_path = Path(staged.name)
                staged.write(payload)
                staged.flush()
                os.fsync(staged.fileno())
            os.link(staged_path, args.out)
        finally:
            if staged_path is not None:
                staged_path.unlink(missing_ok=True)
        stored, _ = _load(args.out)
        if stored != report:
            raise ContractError("factor source audit changed on write")
    except (ContractError, OSError, KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"status": "audit_rejected", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"status": "diagnostic_report_created", "generation_id": report["generation_id"],
                      "session_count": report["session_count"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
