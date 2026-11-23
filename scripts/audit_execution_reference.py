#!/usr/bin/env python3
"""Compare reviewed execution facts with bound raw Tushare price-limit snapshots.

This is a diagnostic comparison of historical values. A snapshot fetched after
its represented session does not certify that the same response was visible at
that session's open. The report always records that limitation.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from uq.backtest.execution_facts import ExecutionFactsStore
from uq.contracts.manifest import load_canonical_manifest
from uq.contracts.paths import reject_symlinks_within
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


FIELDS = "ts_code,trade_date,pre_close,up_limit,down_limit"
REQUIRED_COLUMNS = set(FIELDS.split(","))
CODE_SUFFIXES = {"SH": "XSHG", "SZ": "XSHE", "BJ": "XBSE"}


def _reference_frame(day: str, frame: pd.DataFrame) -> pd.DataFrame:
    if not REQUIRED_COLUMNS <= set(frame.columns):
        raise ContractError(f"stk_limit snapshot for {day} lacks reference columns")
    if not frame["trade_date"].astype(str).eq(day.replace("-", "")).all():
        raise ContractError(f"stk_limit snapshot for {day} contains another session")
    instruments: list[str] = []
    for code in frame["ts_code"]:
        match = re.fullmatch(r"([0-9]{6})\.(SH|SZ|BJ)", str(code))
        if match is None:
            raise ContractError(f"stk_limit snapshot for {day} has an invalid code")
        instruments.append(f"{match[1]}.{CODE_SUFFIXES[match[2]]}")
    result = frame[["pre_close", "up_limit", "down_limit"]].copy()
    result.insert(0, "instrument", instruments)
    if result["instrument"].duplicated().any():
        raise ContractError(f"stk_limit snapshot for {day} has duplicate instruments")
    for column in ("pre_close", "up_limit", "down_limit"):
        original = result[column]
        numeric = pd.to_numeric(original, errors="coerce")
        # The vendor can return a zero lower band alongside 99999.99 as an
        # apparent placeholder. Preserve it for audit, but never compare it
        # as an executable price limit.
        if (numeric.notna().ne(original.notna()).any()
                or not np.isfinite(numeric.dropna().to_numpy(dtype=float)).all()
                or numeric.dropna().lt(0).any()
                or (column == "pre_close" and numeric.dropna().eq(0).any())):
            raise ContractError(f"stk_limit snapshot for {day} has invalid {column}")
        result[column] = numeric.astype(float)
    if result["up_limit"].notna().ne(result["down_limit"].notna()).any():
        raise ContractError(f"stk_limit snapshot for {day} has incomplete price bands")
    if (result["up_limit"] < result["down_limit"]).any():
        raise ContractError(f"stk_limit snapshot for {day} has inverted price bands")
    return result


def _compare_day(day: str, facts: pd.DataFrame, source: pd.DataFrame) -> dict[str, Any]:
    reference = _reference_frame(day, source)
    joined = facts.merge(reference, on="instrument", how="left", validate="one_to_one")
    preclose = joined["pre_close"].notna()
    source_zero_bands = reference["up_limit"].eq(0) | reference["down_limit"].eq(0)
    source_placeholder_bands = reference["up_limit"].eq(99999.99) & reference["down_limit"].eq(0)
    matched_zero_bands = joined["up_limit"].eq(0) | joined["down_limit"].eq(0)
    bands = joined["up_limit"].gt(0) & joined["down_limit"].gt(0)
    fact_bands = joined["has_price_limit"]
    raw_diff = preclose & (joined["raw_previous_close"] - joined["pre_close"]).abs().gt(1e-8)
    reference_diff = preclose & (joined["limit_reference_price"] - joined["pre_close"]).abs().gt(1e-8)
    suspended = joined["suspended"]
    comparable_bands = bands & fact_bands
    unlimited_with_source = ~fact_bands & bands
    band_diff = comparable_bands & (
        (joined["limit_up"] - joined["up_limit"]).abs().gt(1e-8)
        | (joined["limit_down"] - joined["down_limit"]).abs().gt(1e-8)
    )
    return {
        "date": day,
        "fact_rows": len(facts),
        "source_rows": len(source),
        "source_preclose_available": int(preclose.sum()),
        "source_preclose_missing": int((~preclose).sum()),
        "raw_previous_close_discrepancies": int(raw_diff.sum()),
        "limit_reference_discrepancies": int(reference_diff.sum()),
        "active_reference_discrepancies": int((reference_diff & ~suspended).sum()),
        "suspended_reference_discrepancies": int((reference_diff & suspended).sum()),
        "comparable_price_bands": int(comparable_bands.sum()),
        "price_band_discrepancies": int(band_diff.sum()),
        "source_zero_price_bands": int(source_zero_bands.sum()),
        "source_99999_99_0_placeholders": int(source_placeholder_bands.sum()),
        "matched_zero_price_bands": int(matched_zero_bands.sum()),
        "facts_limited_without_source_bands": int((fact_bands & ~bands).sum()),
        "facts_unlimited_with_source_bands": int(unlimited_with_source.sum()),
        "suspended_facts_unlimited_with_source_bands": int(
            (unlimited_with_source & suspended).sum()),
        "active_facts_unlimited_with_source_bands": int(
            (unlimited_with_source & ~suspended).sum()),
    }


def _raw_daily_frame(day: str, raw_bytes: bytes) -> pd.DataFrame:
    try:
        frame = pd.read_csv(io.BytesIO(raw_bytes), dtype={"ts_code": str, "trade_date": str})
    except (UnicodeError, ValueError, pd.errors.ParserError) as exc:
        raise ContractError(f"raw Tushare daily response for {day} is malformed") from exc
    if not {"ts_code", "trade_date", "pre_close"} <= set(frame.columns):
        raise ContractError(f"raw Tushare daily response for {day} lacks pre_close")
    if not frame["trade_date"].eq(day.replace("-", "")).all():
        raise ContractError(f"raw Tushare daily response for {day} contains another session")
    instruments = []
    for code in frame["ts_code"]:
        match = re.fullmatch(r"([0-9]{6})\.(SH|SZ|BJ)", str(code))
        if match is None:
            raise ContractError(f"raw Tushare daily response for {day} has an invalid code")
        instruments.append(f"{match[1]}.{CODE_SUFFIXES[match[2]]}")
    result = pd.DataFrame({"instrument": instruments, "daily_pre_close": pd.to_numeric(
        frame["pre_close"], errors="coerce"
    )})
    if result["instrument"].duplicated().any():
        raise ContractError(f"raw Tushare daily response for {day} has duplicate instruments")
    original = frame["pre_close"]
    numeric = result["daily_pre_close"]
    if (numeric.notna().ne(original.notna()).any()
            or not np.isfinite(numeric.dropna().to_numpy(dtype=float)).all()
            or numeric.dropna().le(0).any()):
        raise ContractError(f"raw Tushare daily response for {day} has invalid pre_close")
    return result


def _bound_raw_daily(day: str, root: Path) -> tuple[pd.DataFrame, dict[str, str]]:
    partition = root / "canonical" / "bars_daily" / "v2" / f"date={day}"
    manifest_path = partition / "manifest.json"
    reject_symlinks_within(root, manifest_path, label="canonical source manifest")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError(f"canonical source manifest for {day} is unavailable") from exc
    load_canonical_manifest(manifest)
    if (manifest["dataset"] != "bars_daily" or manifest["schema_version"] != "v2"
            or manifest["partition_date"] != day):
        raise ContractError(f"canonical source manifest for {day} has the wrong partition")
    artifact = manifest.get("raw_artifacts", {}).get("tushare")
    if not isinstance(artifact, dict) or not isinstance(artifact.get("artifact_ref"), str):
        raise ContractError(f"canonical source manifest for {day} lacks raw Tushare binding")
    raw_path = root / artifact["artifact_ref"]
    reject_symlinks_within(root, raw_path, label="raw Tushare source")
    if not re.fullmatch(r"raw/" + re.escape(day) + r"/tushare-[0-9a-f]+\.bin", artifact["artifact_ref"]):
        raise ContractError(f"canonical source manifest for {day} has an invalid raw artifact path")
    try:
        raw_bytes = raw_path.read_bytes()
    except OSError as exc:
        raise ContractError(f"raw Tushare daily response for {day} is unavailable") from exc
    digest = hashlib.sha256(raw_bytes).hexdigest()
    if digest != artifact.get("checksum_sha256"):
        raise ContractError(f"raw Tushare daily response for {day} failed checksum validation")
    return _raw_daily_frame(day, raw_bytes), {
        "date": day,
        "canonical_manifest_generation_id": manifest["generation_id"],
        "artifact_ref": artifact["artifact_ref"],
        "checksum_sha256": digest,
    }


def _crosscheck_daily(day: str, facts: pd.DataFrame, source: pd.DataFrame,
                      daily: pd.DataFrame) -> dict[str, Any]:
    reference = _reference_frame(day, source)[["instrument", "pre_close"]]
    joined = facts[["instrument", "suspended", "limit_reference_price"]].merge(
        reference, on="instrument", how="left", validate="one_to_one"
    ).merge(daily, on="instrument", how="left", validate="one_to_one")
    reference_diff = joined["pre_close"].notna() & (
        joined["limit_reference_price"] - joined["pre_close"]
    ).abs().gt(1e-8)
    has_daily = joined["daily_pre_close"].notna()
    daily_matches_source = has_daily & joined["pre_close"].notna() & (
        joined["daily_pre_close"] - joined["pre_close"]
    ).abs().le(1e-8)
    daily_matches_fact = has_daily & (
        joined["daily_pre_close"] - joined["limit_reference_price"]
    ).abs().le(1e-8)
    result: dict[str, Any] = {
        "date": day,
        "raw_daily_rows": len(daily),
        "fact_rows_with_daily_preclose": int(has_daily.sum()),
        "fact_rows_with_daily_and_source_preclose": int((has_daily & joined["pre_close"].notna()).sum()),
        "daily_source_preclose_differences": int((has_daily & joined["pre_close"].notna()
                                                  & ~daily_matches_source).sum()),
    }
    for label, suspended in (("active", False), ("suspended", True)):
        mask = reference_diff & joined["suspended"].eq(suspended)
        result[f"{label}_reference_differences"] = int(mask.sum())
        result[f"{label}_difference_daily_matches_source"] = int((mask & daily_matches_source).sum())
        result[f"{label}_difference_daily_matches_fact"] = int((mask & daily_matches_fact).sum())
        result[f"{label}_difference_daily_missing"] = int((mask & ~has_daily).sum())
        result[f"{label}_difference_daily_other"] = int((mask & has_daily
                                                        & ~daily_matches_source & ~daily_matches_fact).sum())
    return result


def audit(
    facts_root: Path, facts_generation: str, snapshot_root: Path, fetch_report: Path,
    *, canonical_source_root: Path | None = None,
) -> dict[str, Any]:
    manifest, facts = ExecutionFactsStore(facts_root).read(facts_generation)
    facts = facts[["date", "instrument", "suspended", "has_price_limit", "limit_up",
                   "limit_down", "limit_reference_price", "raw_previous_close"]].copy()
    report_bytes = fetch_report.read_bytes()
    try:
        fetch = json.loads(report_bytes)
    except ValueError as exc:
        raise ContractError("stk_limit fetch report is malformed") from exc
    if not isinstance(fetch, dict) or fetch.get("endpoint") != "stk_limit" or fetch.get("status") not in {
        "published", "already_present"
    } or not isinstance(fetch.get("results"), list):
        raise ContractError("stk_limit fetch report must describe a completed range")
    by_date: dict[str, str] = {}
    for row in fetch["results"]:
        if not isinstance(row, dict):
            raise ContractError("stk_limit fetch report contains an invalid result")
        query = row.get("query", {})
        if (not isinstance(query, dict)
                or row.get("status") not in {"published", "already_present"}
                or query.get("fields") != FIELDS
                or not isinstance(query.get("trade_date"), str)
                or not re.fullmatch(r"[0-9]{8}", query["trade_date"])
                or not isinstance(row.get("generation_id"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["generation_id"])):
            raise ContractError("stk_limit fetch report contains an invalid result")
        day = f"{query['trade_date'][:4]}-{query['trade_date'][4:6]}-{query['trade_date'][6:]}"
        if day in by_date:
            raise ContractError("stk_limit fetch report repeats a session")
        by_date[day] = row["generation_id"]

    store = TushareDependencyStore(snapshot_root)
    daily: list[dict[str, Any]] = []
    bindings: list[dict[str, str]] = []
    crosschecks: list[dict[str, Any]] = []
    raw_bindings: list[dict[str, str]] = []
    missing_sessions: list[str] = []
    for day, group in facts.groupby("date", sort=True):
        generation = by_date.get(day)
        if generation is None:
            missing_sessions.append(day)
            continue
        source_manifest, source = store.read_frame(generation, dataset="stk_limit")
        if source_manifest["query"] != {
            "trade_date": day.replace("-", ""), "fields": FIELDS
        }:
            raise ContractError(f"stk_limit snapshot for {day} has a different query")
        daily.append(_compare_day(day, group, source))
        if canonical_source_root is not None:
            raw_daily, raw_binding = _bound_raw_daily(day, canonical_source_root)
            crosschecks.append(_crosscheck_daily(day, group, source, raw_daily))
            raw_bindings.append(raw_binding)
        bindings.append({"date": day, "generation_id": generation,
                         "data_checksum_sha256": source_manifest["data_artifact"]["checksum_sha256"]})
    metrics = {
        key: sum(row[key] for row in daily)
        for key in daily[0] if key not in {"date"}
    } if daily else {}
    result = {
        "record_version": 2 if canonical_source_root is not None else 1,
        "kind": "execution_facts_stk_limit_diagnostic_audit",
        "status": "source_coverage_complete" if not missing_sessions else "missing_source_sessions",
        "historical_vintage_verified": False,
        "facts_generation_id": facts_generation,
        "facts_manifest_digest_sha256": manifest["manifest_digest_sha256"],
        "fetch_report_sha256": hashlib.sha256(report_bytes).hexdigest(),
        "source_bindings": bindings,
        "missing_source_sessions": missing_sessions,
        "totals": metrics,
        "daily": daily,
    }
    if canonical_source_root is not None:
        result["raw_daily_crosscheck"] = {
            "source_bindings": raw_bindings,
            "totals": {key: sum(row[key] for row in crosschecks)
                       for key in crosschecks[0] if key != "date"} if crosschecks else {},
            "daily": crosschecks,
        }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts-root", type=Path, required=True)
    parser.add_argument("--facts-generation", required=True)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--fetch-report", type=Path, required=True)
    parser.add_argument("--canonical-source-root", type=Path,
                        help="optional canonical root with checksum-bound raw Tushare daily responses")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    result = audit(args.facts_root, args.facts_generation, args.snapshot_root, args.fetch_report,
                   canonical_source_root=args.canonical_source_root)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                        encoding="utf-8")
    print(json.dumps({"status": result["status"], "out": str(args.out),
                      "sessions": len(result["daily"]), "missing": len(result["missing_source_sessions"])},
                     ensure_ascii=False))
    return 0 if result["status"] == "source_coverage_complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
