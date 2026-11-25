#!/usr/bin/env python3
"""Fetch bounded Tushare research inputs into the immutable source-data store.

This stores raw provider responses only. It does not approve their quality,
declare them canonical, or make them safe for same-session backtests. Tokens are
read from the process environment by ``Tushare2kAdapter``; this command never
loads ``.env`` or prints credential values.

Examples:
    python scripts/fetch_tushare_dependency.py --endpoint daily \
      --filter ts_code=920680.BJ --filter start_date=20240601 \
      --filter end_date=20240705 --filter fields=ts_code,trade_date,close,pre_close
    python scripts/fetch_tushare_dependency.py --endpoint daily_basic \
      --filter trade_date=20261030
    python scripts/fetch_tushare_dependency.py --endpoint income \
      --filter ts_code=600000.SH --filter start_date=20200101 \
      --filter end_date=20261031
    python scripts/fetch_tushare_dependency.py --endpoint daily_basic \
      --range-start 2025-01-01 --range-end 2025-12-31 --max-requests 367
    python scripts/fetch_tushare_dependency.py --endpoint namechange \
      --announcement-start 1990-01-01 --announcement-end 2026-09-14 \
      --max-requests 37
    python scripts/fetch_tushare_dependency.py --endpoint dividend \
      --announcement-start 2022-01-01 --announcement-end 2023-12-31 \
      --dividend-empty-days-report data/reports/dividend-fetch-2022.json \
      --dividend-empty-days-report data/reports/dividend-fetch-2023.json \
      --max-requests 270
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from uq.adapters.tushare import TUSHARE_RESEARCH_ENDPOINTS
from uq.adapters.tushare_2k import Tushare2kAdapter
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError

_DATE_RANGE_ENDPOINTS = frozenset({"daily", "adj_factor", "daily_basic", "moneyflow", "hk_hold", "top_list", "suspend_d", "stk_limit"})
_EXACT_SESSION_ENDPOINTS = frozenset({
    "daily", "adj_factor", "daily_basic", "moneyflow", "top_list", "suspend_d", "stk_limit",
})
_NONEMPTY_SESSION_ENDPOINTS = frozenset({"daily", "adj_factor", "daily_basic", "moneyflow", "stk_limit"})
_NAMECHANGE_FIELDS = "ts_code,name,start_date,end_date,ann_date,change_reason"
_DAILY_FIELDS = "ts_code,trade_date,open,high,low,close,pre_close,vol,amount"
_DIVIDEND_FIELDS = (
    "ts_code,end_date,ann_date,div_proc,stk_div,stk_bo_rate,stk_co_rate,"
    "cash_div,cash_div_tax,record_date,ex_date,pay_date,div_listdate,imp_ann_date"
)
DEFAULT_STORE_ROOT = Path("data/trading-grade-history/source")


def parse_filters(items: list[str]) -> dict[str, str]:
    filters: dict[str, str] = {}
    for item in items:
        key, separator, value = item.partition("=")
        if not separator or not key.strip() or not value.strip():
            raise ContractError("each --filter must be a non-empty KEY=VALUE pair")
        key = key.strip()
        if key in filters:
            raise ContractError(f"duplicate query filter: {key}")
        filters[key] = value.strip()
    return filters


def _redact(error: str, tokens: list[str]) -> str:
    for token in tokens:
        if token:
            error = error.replace(token, "[redacted]")
    return error


def _write_summary(path: Path | None, report: dict[str, Any]) -> None:
    text = json.dumps(report, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    if path is None:
        print(text, end="")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(json.dumps({"summary": str(path), "status": report["status"]}, ensure_ascii=False))


def _validate_session_response(endpoint: str, query: dict[str, Any], frame: Any) -> None:
    if endpoint in _NONEMPTY_SESSION_ENDPOINTS and frame.empty:
        raise ContractError(f"{endpoint} session response is empty")
    if frame.empty:
        return
    if "trade_date" not in frame or set(frame["trade_date"].astype(str)) != {query["trade_date"]}:
        raise ContractError(f"{endpoint} session response does not match its requested trade_date")


def _validate_dividend_response(query: dict[str, Any], frame: Any) -> None:
    if "ann_date" not in query:
        raise ContractError("dividend response requires a bounded ann_date")
    if not frame.empty and (
        "ann_date" not in frame or set(frame["ann_date"].astype(str)) != {query["ann_date"]}
    ):
        raise ContractError("dividend response does not match its requested ann_date")


def _dividend_empty_days(
    report_paths: list[Path], *, start: dt.date, end: dt.date, max_requests: int
) -> list[dt.date]:
    """Use old completed fetch reports for discovery, never as source evidence."""
    if not report_paths:
        raise ContractError("dividend empty-day backfill requires a completed fetch report")
    covered: set[dt.date] = set()
    empty: set[dt.date] = set()
    classifications: dict[dt.date, bool] = {}
    for path in report_paths:
        if path.is_symlink():
            raise ContractError("dividend fetch report must not be a symlink")
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            window = report["query_window"]
            lower = dt.date.fromisoformat(window["start"])
            upper = dt.date.fromisoformat(window["end"])
            categories = [report[key] for key in ("empty_days", "published", "already_present")]
            all_days = [dt.date.fromisoformat(value) for group in categories for value in group]
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ContractError(f"unreadable dividend fetch report: {path}") from exc
        expected = {lower + dt.timedelta(days=offset) for offset in range((upper - lower).days + 1)}
        if (report.get("status") != "completed" or lower > upper
                or report.get("queried_days") != len(expected)
                or report.get("last_completed_date") != upper.isoformat()
                or len(all_days) != len(set(all_days)) or set(all_days) != expected):
            raise ContractError(f"dividend fetch report does not cover its complete window: {path}")
        for value in report["empty_days"]:
            day = dt.date.fromisoformat(value)
            if day in classifications and not classifications[day]:
                raise ContractError("dividend fetch reports disagree on an empty announcement day")
            classifications[day] = True
        for group in (report["published"], report["already_present"]):
            for value in group:
                day = dt.date.fromisoformat(value)
                if day in classifications and classifications[day]:
                    raise ContractError("dividend fetch reports disagree on an empty announcement day")
                classifications[day] = False
        covered.update(expected)
        empty.update(dt.date.fromisoformat(value) for value in report["empty_days"])
    requested = {start + dt.timedelta(days=offset) for offset in range((end - start).days + 1)}
    if not requested <= covered:
        raise ContractError("dividend fetch reports do not cover the requested announcement window")
    selected = sorted(empty & requested)
    if max_requests <= 0 or len(selected) > max_requests:
        raise ContractError(
            f"dividend empty-day backfill needs {len(selected)} requests, over budget {max_requests}"
        )
    return selected


def _one_query(
    adapter: Tushare2kAdapter,
    store: TushareDependencyStore,
    endpoint: str,
    query: dict[str, Any],
    *,
    refresh: bool,
) -> dict[str, Any]:
    if not refresh:
        existing = store.existing_generation_for_query(endpoint, query)
        if existing is not None:
            if endpoint in _EXACT_SESSION_ENDPOINTS and "trade_date" in query:
                _, existing_frame = store.read_frame(existing["generation_id"], dataset=endpoint)
                _validate_session_response(endpoint, query, existing_frame)
            if endpoint == "dividend":
                _, existing_frame = store.read_frame(existing["generation_id"], dataset=endpoint)
                _validate_dividend_response(query, existing_frame)
            return {
                "status": "already_present",
                "query": query,
                "generation_id": existing["generation_id"],
                "row_count": existing["row_count"],
                "data_checksum_sha256": existing["data_artifact"]["checksum_sha256"],
            }
    frame = adapter.research_data(endpoint, **query)
    if endpoint in _EXACT_SESSION_ENDPOINTS and "trade_date" in query:
        _validate_session_response(endpoint, query, frame)
    if endpoint == "dividend":
        _validate_dividend_response(query, frame)
    fetched_at = dt.datetime.now(dt.timezone.utc)
    manifest = store.publish(
        endpoint,
        query=query,
        source_fetched_at=fetched_at,
        frame=frame,
    )
    return {
        "status": "published",
        "query": query,
        "generation_id": manifest["generation_id"],
        "row_count": manifest["row_count"],
        "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True, choices=sorted(TUSHARE_RESEARCH_ENDPOINTS))
    parser.add_argument("--store-root", type=Path, default=DEFAULT_STORE_ROOT)
    parser.add_argument("--filter", action="append", default=[], metavar="KEY=VALUE",
                        help="bounded Tushare query filter; repeat for multiple filters")
    parser.add_argument("--range-start", help="fetch each Tushare trading session in this date range")
    parser.add_argument("--range-end", help="fetch each Tushare trading session in this date range")
    parser.add_argument("--announcement-start", help="start announcement date for annual namechange queries")
    parser.add_argument("--announcement-end", help="end announcement date for annual namechange queries")
    parser.add_argument("--dividend-empty-days-report", action="append", type=Path, default=[],
                        help="completed dividend fetch report used only to discover empty days; repeatable")
    parser.add_argument("--max-requests", type=int, default=0,
                        help="required request budget for a range fetch, including its calendar query")
    parser.add_argument("--session-interval-seconds", type=float, default=0.5)
    parser.add_argument("--refresh", action="store_true",
                        help="fetch even when an identical query already has a verified snapshot")
    parser.add_argument("--summary-out", type=Path,
                        help="optional run summary path; defaults to stdout")
    args = parser.parse_args(argv)

    if args.session_interval_seconds < 0:
        raise SystemExit("--session-interval-seconds must not be negative")

    adapter = Tushare2kAdapter()
    store = TushareDependencyStore(args.store_root)
    reports: list[dict[str, Any]] = []
    tokens = [value.strip() for value in os.environ.get("TUSHARE_2K_TOKEN", "").split(",") if value.strip()]
    try:
        range_requested = args.range_start is not None or args.range_end is not None
        announcement_requested = args.announcement_start is not None or args.announcement_end is not None
        if args.dividend_empty_days_report and (args.endpoint != "dividend" or not announcement_requested):
            raise ContractError("dividend empty-day reports require a dividend announcement range")
        if range_requested and announcement_requested:
            raise ContractError("session and announcement ranges cannot be combined")
        if range_requested:
            if args.filter:
                raise ContractError("--filter cannot be combined with --range-start/--range-end")
            if args.endpoint not in _DATE_RANGE_ENDPOINTS:
                raise ContractError(
                    f"{args.endpoint} does not support per-session range fetches"
                )
            if args.range_start is None or args.range_end is None:
                raise ContractError("range fetch requires both --range-start and --range-end")
            start = dt.date.fromisoformat(args.range_start)
            end = dt.date.fromisoformat(args.range_end)
            if end < start:
                raise ContractError("range end precedes range start")
            if args.max_requests <= 0 or args.max_requests < (end - start).days + 1:
                raise ContractError(
                    "range fetch requires --max-requests at least as large as the calendar-day span"
                )
            sessions = sorted(adapter.trade_dates(start.isoformat(), end.isoformat()))
            if len(sessions) + 1 > args.max_requests:
                raise ContractError(
                    f"range requires {len(sessions) + 1} requests including trade_cal, "
                    f"over budget {args.max_requests}"
                )
            for index, session in enumerate(sessions):
                query = {"trade_date": session.strftime("%Y%m%d")}
                if args.endpoint == "daily":
                    query["fields"] = _DAILY_FIELDS
                if args.endpoint == "suspend_d":
                    query["suspend_type"] = "S"
                if args.endpoint == "stk_limit":
                    query["fields"] = "ts_code,trade_date,pre_close,up_limit,down_limit"
                result = _one_query(adapter, store, args.endpoint, query, refresh=args.refresh)
                reports.append(result)
                if len(reports) % 50 == 0:
                    print(
                        f"{args.endpoint}: completed {len(reports)} of {len(sessions)} sessions",
                        file=sys.stderr,
                        flush=True,
                    )
                if (result["status"] == "published" and index + 1 < len(sessions)
                        and args.session_interval_seconds):
                    time.sleep(args.session_interval_seconds)
        elif announcement_requested:
            if args.filter:
                raise ContractError("--filter cannot be combined with an announcement range")
            if args.endpoint not in {"namechange", "dividend"}:
                raise ContractError("announcement range is supported only for namechange or dividend backfill")
            if args.announcement_start is None or args.announcement_end is None:
                raise ContractError("announcement range requires both endpoints")
            start = dt.date.fromisoformat(args.announcement_start)
            end = dt.date.fromisoformat(args.announcement_end)
            if end < start:
                raise ContractError("announcement end precedes start")
            if args.endpoint == "dividend":
                days = _dividend_empty_days(
                    args.dividend_empty_days_report, start=start, end=end,
                    max_requests=args.max_requests,
                )
                for index, day in enumerate(days):
                    query = {"ann_date": day.strftime("%Y%m%d"), "fields": _DIVIDEND_FIELDS}
                    result = _one_query(adapter, store, "dividend", query, refresh=args.refresh)
                    reports.append(result)
                    if len(reports) % 50 == 0:
                        print(
                            f"dividend: completed {len(reports)} of {len(days)} announcement days",
                            file=sys.stderr, flush=True,
                        )
                    if (result["status"] == "published" and index + 1 < len(days)
                            and args.session_interval_seconds):
                        time.sleep(args.session_interval_seconds)
            else:
                year_count = end.year - start.year + 1
                if args.max_requests <= 0 or args.max_requests < year_count:
                    raise ContractError(
                        f"announcement range requires {year_count} requests, over budget {args.max_requests}"
                    )
                for year in range(start.year, end.year + 1):
                    lower = max(start, dt.date(year, 1, 1))
                    upper = min(end, dt.date(year, 12, 31))
                    query = {
                        "start_date": lower.strftime("%Y%m%d"),
                        "end_date": upper.strftime("%Y%m%d"),
                        "fields": _NAMECHANGE_FIELDS,
                    }
                    result = _one_query(adapter, store, args.endpoint, query, refresh=args.refresh)
                    reports.append(result)
                    if (result["status"] == "published" and year < end.year
                            and args.session_interval_seconds):
                        time.sleep(args.session_interval_seconds)
        else:
            if args.range_start is not None or args.range_end is not None:
                raise ContractError("date range requires both range endpoints")
            if args.max_requests not in (0, 1):
                raise ContractError("single-query fetch uses exactly one endpoint request")
            query = parse_filters(args.filter)
            reports.append(_one_query(
                adapter, store, args.endpoint, query, refresh=args.refresh
            ))
    except (ContractError, OSError, ValueError) as exc:
        report = {
            "record_version": 1,
            "kind": "tushare_dependency_fetch",
            "endpoint": args.endpoint,
            "store_root": str(args.store_root),
            "status": "failed",
            "completed_queries": reports,
            "error": _redact(str(exc), tokens),
        }
        _write_summary(args.summary_out, report)
        return 2

    report = {
        "record_version": 1,
        "kind": "tushare_dependency_fetch",
        "endpoint": args.endpoint,
        "store_root": str(args.store_root),
        "status": "published" if any(item["status"] == "published" for item in reports)
        else "already_present",
        "query_count": len(reports),
        "row_count": sum(item["row_count"] for item in reports),
        "results": reports,
    }
    _write_summary(args.summary_out, report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
