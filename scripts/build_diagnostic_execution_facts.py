#!/usr/bin/env python3
"""Build source-linked diagnostic execution facts from canonical bars.

The builder uses prior-session raw closes and Tushare's next-session
``pre_close`` as the limit reference. It carries the last observed close across
suspensions. Historical ST and industry labels are unavailable and remain null
or false; the output is explicitly diagnostic, not strict PIT certification.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
from pathlib import Path
from typing import Any

import pandas as pd

from uq.backtest.execution_facts import ExecutionFactsStore
from uq.contracts.artifacts import UniverseSnapshotStore
from uq.contracts.canonical_v2 import read_canonical_partition
from uq.contracts.schema import load_schema
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


RAW_FIELDS = "ts_code,trade_date,open,high,low,close,pre_close,vol,amount"


def _raw_code(instrument: str) -> str:
    suffix = {".XSHG": ".SH", ".XSHE": ".SZ", ".XBSE": ".BJ"}.get(instrument[-5:])
    if suffix is None:
        raise ContractError("execution-facts instrument exchange is invalid")
    return f"{instrument[:6]}{suffix}"


def _board(instrument: str) -> str:
    code, exchange = instrument.split(".")
    if exchange == "XBSE":
        return "bse"
    if exchange == "XSHG" and code.startswith(("688", "689")):
        return "star"
    if exchange == "XSHE" and code.startswith(("300", "301")):
        return "chinext"
    return "main"


def _raw_frame(store: TushareDependencyStore, day: dt.date) -> pd.DataFrame:
    query = {"fields": RAW_FIELDS, "trade_date": day.strftime("%Y%m%d")}
    manifest = store.existing_generation_for_query("daily", query)
    if manifest is None:
        raise ContractError(f"raw daily snapshot is missing for {day.isoformat()}")
    _, frame = store.read_frame(manifest["generation_id"], dataset="daily")
    if frame.empty or frame["ts_code"].duplicated().any():
        raise ContractError(f"raw daily snapshot is empty or duplicated for {day.isoformat()}")
    return frame


def build_day_facts(
    *,
    day: dt.date,
    bars: pd.DataFrame,
    raw: pd.DataFrame,
    active: set[str],
    previous_close: dict[str, float],
    instruments: set[str],
) -> pd.DataFrame:
    """Create one pre-open facts partition and update caller-owned carried state."""
    if bars["instrument"].duplicated().any():
        raise ContractError(f"canonical bars contain duplicate instruments on {day}")
    current = bars.loc[bars["instrument"].isin(instruments)].copy()
    active.update(str(value) for value in current["instrument"])
    if not active:
        raise ContractError(f"no scoped instruments were observed by {day}")
    raw_by_instrument = {
        str(row["ts_code"])[:-3]
        + {".SH": ".XSHG", ".SZ": ".XSHE", ".BJ": ".XBSE"}[str(row["ts_code"])[-3:]]:
        row
        for row in raw.to_dict(orient="records")
    }
    rows = []
    for instrument in sorted(active):
        bar = current.loc[current["instrument"].eq(instrument)]
        bar_row = None if bar.empty else bar.iloc[0].to_dict()
        raw_row = raw_by_instrument.get(instrument)
        prior = previous_close.get(instrument)
        reference = None if raw_row is None else _finite_positive(raw_row.get("pre_close"))
        if prior is None and reference is not None:
            prior = reference
        if prior is None and bar_row is not None:
            prior = _finite_positive(bar_row.get("close"))
        if prior is None:
            raise ContractError(f"no prior close is available for {instrument} on {day}")
        suspended = bar_row is None or str(bar_row.get("status")) != "trading"
        up = None if bar_row is None else _finite_positive(bar_row.get("limit_up"))
        down = None if bar_row is None else _finite_positive(bar_row.get("limit_down"))
        valid_band = (
            up is not None and down is not None and up < 99999.99
            and down > 0 and up > down
        )
        limit_reference = prior if reference is None else reference
        if valid_band:
            limit_reference = min(max(limit_reference, down), up)
        rows.append({
            "date": day.isoformat(),
            "instrument": instrument,
            "visible_at": f"{day.isoformat()}T09:00:00+08:00",
            "board": _board(instrument),
            "is_st": False,
            "suspended": suspended,
            "has_price_limit": valid_band,
            "limit_up": up if valid_band else None,
            "limit_down": down if valid_band else None,
            "limit_reference_price": limit_reference,
            "raw_previous_close": prior,
            "buy_lot": 100,
            "min_buy_shares": 100,
            "sell_lot": 100,
            "industry": None,
        })
        if bar_row is not None:
            close = _finite_positive(bar_row.get("close"))
            if close is not None:
                previous_close[instrument] = close
    return pd.DataFrame(rows)


def _finite_positive(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def build_execution_facts(
    *,
    canonical_root: Path,
    raw_source_root: Path,
    universe_root: Path,
    universe_id: str,
    universe_generation_id: str,
    start: dt.date,
    end: dt.date,
) -> tuple[dict[str, Any], pd.DataFrame]:
    if end < start:
        raise ContractError("execution-facts window is reversed")
    members = UniverseSnapshotStore(universe_root).read_members(
        universe_generation_id,
        universe_id=universe_id,
        requested_valid_from=start,
        requested_valid_to=end,
    )
    instruments = set(members["instrument"].astype(str))
    if not instruments:
        raise ContractError("execution-facts universe is empty")
    schema = load_schema(
        Path(__file__).resolve().parents[1] / "config/schemas/bars_daily.v2.yaml"
    )
    sessions = sorted(
        dt.date.fromisoformat(path.name.removeprefix("date="))
        for path in (
            canonical_root / "canonical/bars_daily/v2"
        ).iterdir()
        if path.is_dir() and start <= dt.date.fromisoformat(
            path.name.removeprefix("date=")
        ) <= end
    )
    if not sessions or sessions[0] != start or sessions[-1] != end:
        raise ContractError("canonical partitions do not exactly cover the facts window")
    all_sessions = sorted(
        dt.date.fromisoformat(path.name.removeprefix("date="))
        for path in (canonical_root / "canonical/bars_daily/v2").iterdir()
        if path.is_dir()
    )
    earlier = [day for day in all_sessions if day < start]
    if not earlier:
        raise ContractError("execution facts require a prior-session raw close")
    prior_session = earlier[-1]
    raw_store = TushareDependencyStore(raw_source_root)
    prior_raw = _raw_frame(raw_store, prior_session)
    previous_close = {
        str(row["ts_code"])[:-3]
        + {".SH": ".XSHG", ".SZ": ".XSHE", ".BJ": ".XBSE"}[str(row["ts_code"])[-3:]]:
        float(row["close"])
        for row in prior_raw.to_dict(orient="records")
        if _finite_positive(row.get("close")) is not None
        and (
            str(row["ts_code"])[:-3]
            + {".SH": ".XSHG", ".SZ": ".XSHE", ".BJ": ".XBSE"}[str(row["ts_code"])[-3:]]
        ) in instruments
    }
    # A long suspension can leave a current index member absent from both the
    # seed session and the window's first session. Walk backwards until each
    # instrument has its last valid pre-window close; names not listed yet are
    # intentionally excluded rather than assigned a fabricated price.
    missing = instruments - set(previous_close)
    for prior in reversed([day for day in earlier if day < prior_session]):
        if not missing:
            break
        historical = read_canonical_partition(canonical_root, schema, prior)
        selected = historical.loc[historical["instrument"].isin(missing)]
        for row in selected.to_dict(orient="records"):
            close = _finite_positive(row.get("close"))
            if close is not None:
                previous_close[str(row["instrument"])] = close
                missing.discard(str(row["instrument"]))
    active = set(previous_close)
    pieces = []
    for session in sessions:
        bars = read_canonical_partition(canonical_root, schema, session)
        raw = _raw_frame(raw_store, session)
        pieces.append(build_day_facts(
            day=session, bars=bars, raw=raw, active=active,
            previous_close=previous_close, instruments=instruments,
        ))
    frame = pd.concat(pieces, ignore_index=True)
    manifest = {
        "prior_session": prior_session.isoformat(),
        "scope_instruments": len(instruments),
        "session_count": len(sessions),
        "row_count": len(frame),
        "historical_st_verified": False,
        "historical_industry_verified": False,
        "historical_open_visibility_verified": False,
        "diagnostic_only": True,
    }
    return manifest, frame


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--canonical-root", type=Path, required=True)
    parser.add_argument("--raw-source-root", type=Path, required=True)
    parser.add_argument("--universe-root", type=Path, required=True)
    parser.add_argument("--universe-id", required=True)
    parser.add_argument("--universe-generation-id", required=True)
    parser.add_argument("--start", type=dt.date.fromisoformat, required=True)
    parser.add_argument("--end", type=dt.date.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    summary, frame = build_execution_facts(
        canonical_root=args.canonical_root,
        raw_source_root=args.raw_source_root,
        universe_root=args.universe_root,
        universe_id=args.universe_id,
        universe_generation_id=args.universe_generation_id,
        start=args.start,
        end=args.end,
    )
    published = ExecutionFactsStore(args.canonical_root).publish(
        frame,
        source_id="canonical-v2 + Tushare raw daily diagnostic execution facts",
        source_approval_ref=(
            "DIAGNOSTIC ONLY: prior raw close and next-session pre-close from "
            "checksum-pinned Tushare snapshots; ST/industry unavailable; "
            "visible_at is a declared simulation assumption"
        ),
    )
    report = {
        "producer": "scripts/build_diagnostic_execution_facts.py",
        **summary,
        "execution_facts_binding": {
            "generation_id": published["generation_id"],
            "manifest_digest_sha256": published["manifest_digest_sha256"],
            "data_checksum_sha256": published["data_checksum_sha256"],
            "logical_checksum_sha256": published["logical_checksum_sha256"],
        },
        "window_start": published["window_start"],
        "window_end": published["window_end"],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
