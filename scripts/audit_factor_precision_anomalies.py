#!/usr/bin/env python3
"""Recompute the annual adjustment-factor precision candidates from source rows."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from uq.contracts.canonical_v2 import read_canonical_partition
from uq.contracts.dividend_events import DividendEventStore
from uq.contracts.gate_contracts import sha256_json
from uq.contracts.schema import load_schema
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


DIAGNOSTIC_SHA256 = "610854726179483920281eee44bc2191c343ef6925fa5c82c61de9ec0d79db53"
RAW_FIELDS = "ts_code,trade_date,open,high,low,close,pre_close,vol,amount"


def _ts_code(instrument: str) -> str:
    suffix = {".XSHG": ".SH", ".XSHE": ".SZ", ".XBSE": ".BJ"}.get(instrument[-5:])
    if suffix is None:
        raise ContractError("factor precision instrument exchange is invalid")
    return f"{instrument[:6]}{suffix}"


def _read_manifest(path: Path, expected: str) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError("factor precision diagnostic is unavailable") from exc
    if hashlib.sha256(raw).hexdigest() != expected or not isinstance(value, dict):
        raise ContractError("factor precision diagnostic checksum or shape mismatch")
    return value


def _row(frame: pd.DataFrame, instrument: str, label: str) -> dict[str, Any]:
    selected = frame.loc[frame["instrument"].eq(instrument)]
    if len(selected) != 1:
        raise ContractError(f"{label} must contain exactly one {instrument} row")
    return selected.iloc[0].to_dict()


def _raw_row(frame: pd.DataFrame, ts_code: str, label: str) -> dict[str, Any]:
    selected = frame.loc[frame["ts_code"].eq(ts_code)]
    if len(selected) != 1:
        raise ContractError(f"{label} must contain exactly one {ts_code} row")
    return selected.iloc[0].to_dict()


def validate_precision_candidate(
    candidate: dict[str, Any],
    previous_bar: dict[str, Any],
    current_bar: dict[str, Any],
    previous_raw: dict[str, Any],
    current_raw: dict[str, Any],
) -> dict[str, Any]:
    """Prove one tiny factor edit leaves the governed raw price chain unchanged."""
    instrument = candidate.get("instrument")
    try:
        expected_code = _ts_code(str(instrument))
    except ContractError as exc:
        raise ContractError("precision candidate source identity differs") from exc
    if (not isinstance(instrument, str)
            or previous_raw.get("ts_code") != expected_code
            or current_raw.get("ts_code") != expected_code):
        raise ContractError("precision candidate source identity differs")
    prior_factor = Decimal(str(previous_bar["adj_factor"]))
    current_factor = Decimal(str(current_bar["adj_factor"]))
    delta = current_factor - prior_factor
    expected_delta = Decimal(str(candidate["factor_delta"]))
    prior_close = Decimal(str(previous_raw["close"]))
    current_pre_close = Decimal(str(current_raw["pre_close"]))
    if (not prior_factor.is_finite() or not current_factor.is_finite()
            or prior_factor <= 0 or current_factor <= 0
            or abs(delta) > Decimal("0.0010000001") or delta == 0
            or abs(delta - expected_delta) > Decimal("1e-12")
            or prior_close != current_pre_close
            or prior_close != Decimal(str(candidate["prior_close"]))
            or current_pre_close != Decimal(str(candidate["current_daily_pre_close"]))):
        raise ContractError("precision candidate lacks an unchanged raw price chain")
    return {
        "instrument": instrument,
        "previous_bar_date": candidate["previous_bar_date"],
        "current_bar_date": candidate["current_bar_date"],
        "factor_delta": str(delta),
        "prior_close": str(prior_close),
        "current_daily_pre_close": str(current_pre_close),
    }


def audit_factor_precision(
    diagnostic: dict[str, Any],
    *,
    canonical_root: Path,
    raw_root: Path,
    dividend_root: Path,
) -> dict[str, Any]:
    if (diagnostic.get("kind") != "retrospective_annual_action_gap_classification"
            or diagnostic.get("unmatched_adjustment_changes") != 756
            or not isinstance(diagnostic.get("precision_candidates"), list)
            or not isinstance(diagnostic.get("source_bindings"), list)):
        raise ContractError("factor precision diagnostic lineage is invalid")
    candidates = diagnostic["precision_candidates"]
    if len(candidates) != 752:
        raise ContractError("factor precision candidate count is incomplete")
    bindings = {
        str(row["date"]): row for row in diagnostic["source_bindings"]
        if isinstance(row, dict) and row.get("date") in {"2023-06-01", "2023-07-27"}
    }
    if set(bindings) != {"2023-06-01", "2023-07-27"}:
        raise ContractError("factor precision source-date bindings are incomplete")

    schema = load_schema(
        Path(__file__).resolve().parents[1] / "config/schemas/bars_daily.v2.yaml"
    )
    canonical: dict[str, pd.DataFrame] = {}
    raw_store = TushareDependencyStore(raw_root)
    raw_frames: dict[str, pd.DataFrame] = {}
    raw_bindings: dict[str, dict[str, Any]] = {}

    def canonical_frame(day: str) -> pd.DataFrame:
        if day not in canonical:
            canonical[day] = read_canonical_partition(
                canonical_root, schema, date.fromisoformat(day)
            )
        return canonical[day]

    def raw_frame(day: str) -> pd.DataFrame:
        if day not in raw_frames:
            query = {"fields": RAW_FIELDS, "trade_date": day.replace("-", "")}
            manifest = raw_store.existing_generation_for_query("daily", query)
            if manifest is None:
                raise ContractError(f"raw daily snapshot is missing for {day}")
            _, frame = raw_store.read_frame(manifest["generation_id"], dataset="daily")
            raw_frames[day] = frame
            raw_bindings[day] = {
                "generation_id": manifest["generation_id"],
                "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
            }
        return raw_frames[day]

    for day, binding in bindings.items():
        frame = raw_frame(day)
        if (raw_bindings[day]["generation_id"] != binding["raw_daily_generation_id"]
                or raw_bindings[day]["data_checksum_sha256"]
                != binding["raw_daily_data_sha256"]):
            raise ContractError(f"raw daily binding differs for {day}")
        del frame

    dividend_dates: dict[str, set[str]] = {}
    dividend_store = DividendEventStore(dividend_root)
    for announcement in dividend_store.list_partitions():
        events = dividend_store.read_events(announcement)
        if events.empty:
            continue
        implemented = events.loc[events["div_proc"].astype(str) == "实施"]
        for row in implemented.to_dict(orient="records"):
            ex_date = row.get("ex_date")
            if ex_date is not None and pd.notna(ex_date):
                dividend_dates.setdefault(str(row["instrument"]), set()).add(str(ex_date))

    checked = []
    seen = set()
    for candidate in candidates:
        instrument = candidate["instrument"]
        prior_day = candidate["previous_bar_date"]
        current_day = candidate["current_bar_date"]
        key = (instrument, prior_day, current_day)
        if key in seen:
            raise ContractError("factor precision candidate is duplicated")
        seen.add(key)
        if any(prior_day < ex_date <= current_day
               for ex_date in dividend_dates.get(instrument, ())):
            raise ContractError("factor precision candidate overlaps an implemented dividend")
        checked.append(validate_precision_candidate(
            candidate,
            _row(canonical_frame(prior_day), instrument, prior_day),
            _row(canonical_frame(current_day), instrument, current_day),
            _raw_row(raw_frame(prior_day), _ts_code(instrument), prior_day),
            _raw_row(raw_frame(current_day), _ts_code(instrument), current_day),
        ))
    counts = Counter(row["current_bar_date"] for row in checked)
    if counts != Counter({"2023-06-01": 751, "2023-07-27": 1}):
        raise ContractError("factor precision candidate date distribution changed")
    return {
        "kind": "annual_factor_precision_review",
        "record_version": 1,
        "status": "reviewed_for_factor_change_scope_only",
        "diagnostic_report_sha256": DIAGNOSTIC_SHA256,
        "candidate_count": len(checked),
        "candidate_date_counts": dict(sorted(counts.items())),
        "precision_change_allowlist": sorted(
            checked, key=lambda row: (
                row["current_bar_date"], row["instrument"], row["previous_bar_date"]
            )
        ),
        "raw_daily_bindings": {
            day: raw_bindings[day] for day in sorted(raw_bindings)
        },
        "complete_candidate_set_recomputed": True,
        "economic_event_approval": False,
        "historical_open_visibility_verified": False,
        "scope": (
            "Every candidate has an exact +/-0.001 factor edit, an unchanged "
            "raw close to next pre-close chain, and no implemented dividend in "
            "the interval. This scopes factor-change validation only."
        ),
    }


def audit_factor_precision_window(
    *,
    canonical_root: Path,
    raw_root: Path,
    dividend_root: Path,
    start: date,
    end: date,
) -> dict[str, Any]:
    """Recompute every tiny factor edit in a window from canonical and raw rows."""
    if end < start:
        raise ContractError("factor precision window is reversed")
    schema = load_schema(
        Path(__file__).resolve().parents[1] / "config/schemas/bars_daily.v2.yaml"
    )
    sessions = sorted(
        date.fromisoformat(path.name.split("=", 1)[1])
        for path in (canonical_root / "canonical/bars_daily/v2").iterdir()
        if path.is_dir() and path.name.startswith("date=")
        and start <= date.fromisoformat(path.name.split("=", 1)[1]) <= end
    )
    if not sessions or sessions[0] != start or sessions[-1] != end:
        raise ContractError("canonical partitions do not exactly cover the factor window")
    raw_store = TushareDependencyStore(raw_root)
    raw_frames: dict[str, pd.DataFrame] = {}
    raw_bindings: dict[str, dict[str, str]] = {}

    def raw_frame(day: date) -> pd.DataFrame:
        key = day.isoformat()
        if key not in raw_frames:
            query = {"fields": RAW_FIELDS, "trade_date": day.strftime("%Y%m%d")}
            manifest = raw_store.existing_generation_for_query("daily", query)
            if manifest is None:
                raise ContractError(f"raw daily snapshot is missing for {key}")
            _, frame = raw_store.read_frame(manifest["generation_id"], dataset="daily")
            if frame.empty or frame["ts_code"].duplicated().any():
                raise ContractError(f"raw daily snapshot is empty or duplicated for {key}")
            raw_frames[key] = frame
            raw_bindings[key] = {
                "generation_id": manifest["generation_id"],
                "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
            }
        return raw_frames[key]

    dividend_dates: dict[str, set[date]] = {}
    dividend_store = DividendEventStore(dividend_root)
    for announcement in dividend_store.list_partitions():
        events = dividend_store.read_events(announcement)
        if events.empty:
            continue
        implemented = events.loc[events["div_proc"].astype(str) == "实施"]
        for row in implemented.to_dict(orient="records"):
            ex_date = row.get("ex_date")
            if ex_date is not None and pd.notna(ex_date):
                dividend_dates.setdefault(str(row["instrument"]), set()).add(
                    date.fromisoformat(str(ex_date))
                )

    checked = []
    candidate_days: set[str] = set()
    prior_day = sessions[0]
    prior_bars = read_canonical_partition(canonical_root, schema, prior_day)
    prior_raw = raw_frame(prior_day)
    for current_day in sessions[1:]:
        current_bars = read_canonical_partition(canonical_root, schema, current_day)
        current_raw = raw_frame(current_day)
        previous_by_instrument = {
            str(row["instrument"]): row for row in prior_bars.to_dict(orient="records")
        }
        raw_previous_by_code = {
            str(row["ts_code"]): row for row in prior_raw.to_dict(orient="records")
        }
        raw_current_by_code = {
            str(row["ts_code"]): row for row in current_raw.to_dict(orient="records")
        }
        prior_date = prior_day.isoformat()
        current_date = current_day.isoformat()
        for current_bar in current_bars.to_dict(orient="records"):
            instrument = str(current_bar["instrument"])
            previous_bar = previous_by_instrument.get(instrument)
            if previous_bar is None:
                continue
            try:
                previous_factor = float(previous_bar["adj_factor"])
                current_factor = float(current_bar["adj_factor"])
            except (TypeError, ValueError):
                continue
            if (not math.isfinite(previous_factor) or not math.isfinite(current_factor)
                    or previous_factor <= 0 or current_factor <= 0):
                continue
            delta = current_factor - previous_factor
            if delta == 0 or abs(delta) > 0.0010000001:
                continue
            code = _ts_code(instrument)
            previous_raw_row = raw_previous_by_code.get(code)
            current_raw_row = raw_current_by_code.get(code)
            if previous_raw_row is None or current_raw_row is None:
                continue
            if any(prior_day < ex_date <= current_day
                   for ex_date in dividend_dates.get(instrument, ())):
                continue
            candidate = {
                "instrument": instrument,
                "previous_bar_date": prior_date,
                "current_bar_date": current_date,
                "factor_delta": str(delta),
                "prior_close": previous_raw_row["close"],
                "current_daily_pre_close": current_raw_row["pre_close"],
            }
            try:
                checked.append(validate_precision_candidate(
                    candidate, previous_bar, current_bar,
                    previous_raw_row, current_raw_row,
                ))
            except ContractError:
                continue
            candidate_days.add(current_date)
        prior_day, prior_bars, prior_raw = current_day, current_bars, current_raw

    counts = Counter(row["current_bar_date"] for row in checked)
    report = {
        "kind": "annual_factor_precision_review",
        "record_version": 2,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "status": "reviewed_for_factor_change_scope_only",
        "candidate_count": len(checked),
        "candidate_date_counts": dict(sorted(counts.items())),
        "precision_change_allowlist": sorted(
            checked,
            key=lambda row: (
                row["current_bar_date"], row["instrument"], row["previous_bar_date"]
            ),
        ),
        "raw_daily_bindings": {
            day: raw_bindings[day] for day in sorted(candidate_days)
        },
        "checked_session_count": len(sessions),
        "complete_candidate_set_recomputed": True,
        "economic_event_approval": False,
        "historical_open_visibility_verified": False,
        "scope": (
            "Every candidate in the complete canonical window has an exact "
            "+/-0.001 factor edit, an unchanged raw close to next pre-close "
            "chain, and no implemented dividend in the interval. This scopes "
            "factor-change validation only."
        ),
    }
    report["report_digest_sha256"] = sha256_json(report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnostic-report", type=Path)
    parser.add_argument("--canonical-root", type=Path, required=True)
    parser.add_argument("--raw-source-root", type=Path, required=True)
    parser.add_argument("--dividend-root", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if (args.start is None) != (args.end is None):
        parser.error("window start and end must be supplied together")
    if args.diagnostic_report is not None and args.start is not None:
        parser.error("choose the legacy diagnostic or a complete window, not both")
    if args.diagnostic_report is not None:
        diagnostic = _read_manifest(args.diagnostic_report, DIAGNOSTIC_SHA256)
        report = audit_factor_precision(
            diagnostic,
            canonical_root=args.canonical_root,
            raw_root=args.raw_source_root,
            dividend_root=args.dividend_root,
        )
        report["report_digest_sha256"] = sha256_json(report)
    elif args.start is not None and args.end is not None:
        report = audit_factor_precision_window(
            canonical_root=args.canonical_root,
            raw_root=args.raw_source_root,
            dividend_root=args.dividend_root,
            start=args.start,
            end=args.end,
        )
    else:
        parser.error("supply --diagnostic-report or --start/--end")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, sort_keys=True, indent=2)
        output.write("\n")
    print(json.dumps({
        "out": str(args.out),
        "candidate_count": report["candidate_count"],
        "candidate_date_counts": report["candidate_date_counts"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
