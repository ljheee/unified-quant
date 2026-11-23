#!/usr/bin/env python3
"""Bind a missing TDX prior close to one immutable raw Tushare daily snapshot.

The report is retrospective. Matching historical values do not prove that a
provider delivered the same version before the target session opened.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from scripts.audit_first_observation_prior_close import read_archive
from uq.contracts.canonical_v2 import fsync_dir
from uq.contracts.gate_contracts import canonical_json, sha256_json
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


def audit(
    archive_root: Path, archive_generation: str, snapshot_root: Path,
    daily_generation: str, fetch_report: Path, *, target_date: str, instrument: str,
) -> dict[str, Any]:
    archive = read_archive(archive_root, archive_generation)
    target = [row for row in archive["rows"]
              if row["date"] == target_date and row["instrument"] == instrument]
    if len(target) != 1 or target[0]["tdx_prior_session"] is not None:
        raise ContractError("gap audit requires one exact target with missing TDX history")
    if not re.fullmatch(r"[0-9]{6}\.(XSHG|XSHE|XBSE)", instrument):
        raise ContractError("gap audit target instrument is invalid")
    report_bytes = fetch_report.read_bytes()
    try:
        fetch = json.loads(report_bytes)
    except ValueError as exc:
        raise ContractError("raw daily fetch report is malformed") from exc
    if (not isinstance(fetch, dict) or fetch.get("endpoint") != "daily"
            or fetch.get("status") not in {"published", "already_present"}
            or fetch.get("query_count") != 1 or not isinstance(fetch.get("results"), list)
            or len(fetch["results"]) != 1):
        raise ContractError("gap audit requires one completed raw daily fetch")
    item = fetch["results"][0]
    manifest, frame = TushareDependencyStore(snapshot_root).read_frame(
        daily_generation, dataset="daily"
    )
    suffix = {"XSHG": "SH", "XSHE": "SZ", "XBSE": "BJ"}[instrument.split(".")[1]]
    code = f"{instrument[:6]}.{suffix}"
    end = (date.fromisoformat(target_date) - timedelta(days=1)).strftime("%Y%m%d")
    query = manifest["query"]
    if (not isinstance(item, dict) or item.get("generation_id") != daily_generation
            or item.get("status") not in {"published", "already_present"}
            or item.get("query") != query or item.get("row_count") != len(frame)
            or item.get("data_checksum_sha256") != manifest["data_artifact"]["checksum_sha256"]
            or set(query) != {"ts_code", "start_date", "end_date", "fields"}
            or query["ts_code"] != code or query["end_date"] != end
            or query["fields"] != "ts_code,trade_date,close,pre_close"
            or not re.fullmatch(r"[0-9]{8}", query["start_date"])):
        raise ContractError("raw daily snapshot query or fetch binding differs from target")
    if frame.empty or set(frame) != {"ts_code", "trade_date", "close", "pre_close"}:
        raise ContractError("raw daily snapshot has no exact prior-close rows")
    if not frame["ts_code"].eq(code).all() or frame["trade_date"].duplicated().any():
        raise ContractError("raw daily snapshot has another or duplicate security")
    dates = []
    closes = []
    for raw_day, raw_close in zip(frame["trade_date"], frame["close"]):
        compact = str(raw_day)
        if not re.fullmatch(r"[0-9]{8}", compact):
            raise ContractError("raw daily snapshot has an invalid trade date")
        try:
            day = date.fromisoformat(compact)
        except ValueError as exc:
            raise ContractError("raw daily snapshot has an invalid calendar date") from exc
        if not query["start_date"] <= compact <= end:
            raise ContractError("raw daily snapshot has a row outside its bound query")
        try:
            close = float(raw_close)
        except (TypeError, ValueError) as exc:
            raise ContractError("raw daily snapshot has an invalid close") from exc
        if not math.isfinite(close) or close <= 0:
            raise ContractError("raw daily snapshot has an invalid close")
        dates.append(day)
        closes.append(close)
    index = max(range(len(dates)), key=lambda value: dates[value])
    prior_date, prior_close = dates[index].isoformat(), closes[index]
    reference = target[0]["tushare_stk_limit_pre_close_cny"]
    matches = reference is not None and math.isclose(
        prior_close, reference, rel_tol=0., abs_tol=0.005,
    )
    payload = {
        "record_version": 1, "kind": "first_observation_tushare_raw_prior_close_gap_audit",
        "status": "retrospective_diagnostic_only",
        "historical_vendor_vintage_verified": False,
        "tdx_audit_generation_id": archive_generation,
        "tdx_audit_manifest_sha256": hashlib.sha256(canonical_json(archive)).hexdigest(),
        "raw_daily_fetch_report_sha256": hashlib.sha256(report_bytes).hexdigest(),
        "raw_daily_generation_id": daily_generation,
        "raw_daily_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
        "raw_daily_query": query,
        "raw_daily_row_count": len(frame),
        "target_date": target_date, "instrument": instrument,
        "last_prior_session": prior_date,
        "last_prior_raw_close_cny": prior_close,
        "tushare_stk_limit_pre_close_cny": reference,
        "raw_close_matches_reference": matches,
    }
    payload["generation_id"] = sha256_json(payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, required=True)
    parser.add_argument("--archive-generation", required=True)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--daily-generation", required=True)
    parser.add_argument("--fetch-report", type=Path, required=True)
    parser.add_argument("--target-date", required=True)
    parser.add_argument("--instrument", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    report = audit(
        args.archive_root, args.archive_generation, args.snapshot_root,
        args.daily_generation, args.fetch_report,
        target_date=args.target_date, instrument=args.instrument,
    )
    content = canonical_json(report) + b"\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.is_symlink():
        raise ContractError("gap audit output must not be a symlink")
    if args.out.exists():
        if args.out.read_bytes() != content:
            raise ContractError("immutable gap audit output already has different content")
    else:
        staging = args.out.with_name(f".{args.out.name}.staging-{uuid.uuid4().hex}")
        try:
            with staging.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(staging, args.out)
            except FileExistsError:
                if args.out.is_symlink() or args.out.read_bytes() != content:
                    raise ContractError("immutable gap audit output already has different content")
            fsync_dir(args.out.parent)
        finally:
            staging.unlink(missing_ok=True)
    print(json.dumps({
        "generation_id": report["generation_id"], "out": str(args.out),
        "last_prior_session": report["last_prior_session"],
        "raw_close_matches_reference": report["raw_close_matches_reference"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
