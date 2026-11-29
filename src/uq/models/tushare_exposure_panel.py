"""Build diagnostic three-control exposure panels from existing Tushare snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from ..contracts.gate_contracts import sha256_json
from ..contracts.tushare_dependency import TushareDependencyStore
from ..errors import ContractError
from .factor_exposures import normalize_exposure_panel
from .tushare_factor_candidates import (
    _canonical_calendar,
    _instrument,
    _latest_daily_snapshot_map,
    _number_column,
    _read_raw_partition,
    _trade_date,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_INDUSTRY_QUERY = {"level": "L3", "src": "SW2021"}


@dataclass(frozen=True)
class TushareExposurePanelBundle:
    exposures: pd.DataFrame
    manifest: dict[str, Any]


def _derive_missing_free_float_turnover(
    basics: pd.DataFrame,
) -> tuple[pd.Series, pd.Series]:
    """Derive null free-float turnover only when official share fields reconcile."""
    required = {"turnover_rate_f", "turnover_rate", "total_share", "float_share", "free_share"}
    if required - set(basics):
        raise ContractError(
            f"daily_basic lacks free-float turnover fields: {sorted(required - set(basics))}"
        )
    liquidity = basics["turnover_rate_f"].copy()
    missing = liquidity.isna()
    turnover = basics["turnover_rate"].to_numpy(dtype=float, na_value=np.nan)
    total_share = basics["total_share"].to_numpy(dtype=float, na_value=np.nan)
    float_share = basics["float_share"].to_numpy(dtype=float, na_value=np.nan)
    free_share = basics["free_share"].to_numpy(dtype=float, na_value=np.nan)
    valid = (
        missing.to_numpy()
        & np.isfinite(turnover)
        & np.isfinite(total_share)
        & np.isfinite(float_share)
        & np.isfinite(free_share)
        & (turnover >= 0)
        & (free_share > 0)
        & (free_share <= float_share)
        & (float_share <= total_share)
    )
    derived = np.full(len(basics), np.nan, dtype=float)
    derived[valid] = turnover[valid] * float_share[valid] / free_share[valid]
    valid &= np.isfinite(derived) & (derived >= 0)
    liquidity.loc[valid] = derived[valid]
    return liquidity, pd.Series(valid, index=basics.index)


def _latest_exact_snapshot(
    dependencies: TushareDependencyStore,
    dataset: str,
    query: dict[str, str],
) -> dict[str, Any] | None:
    matches = [
        manifest
        for manifest in dependencies.list_manifests(dataset)
        if manifest.get("query") == query
    ]
    if not matches:
        return None
    return max(
        matches,
        key=lambda item: (item["source_fetched_at"], item["generation_id"]),
    )


def _optional_trade_date(value: object, *, label: str) -> date | None:
    if value is None or pd.isna(value) or not str(value).strip():
        return None
    return _trade_date(value, label=label)


def _validate_industry_intervals(frame: pd.DataFrame) -> pd.DataFrame:
    required = {
        "instrument", "industry", "in_date", "out_date",
        "l3_code", "member_snapshot_generation_id",
    }
    if not required <= set(frame):
        raise ContractError(
            f"industry interval frame is missing columns: {sorted(required - set(frame))}"
        )
    if frame.empty:
        raise ContractError("industry interval frame must be non-empty")
    for instrument, rows in frame.groupby("instrument", sort=False):
        ordered = rows.sort_values(["in_date", "out_date"], kind="mergesort")
        seen = False
        previous_end: date | None = None
        for row in ordered.itertuples(index=False):
            start = _trade_date(row.in_date, label="industry in_date")
            end = _optional_trade_date(row.out_date, label="industry out_date")
            if end is not None and end < start:
                raise ContractError(
                    f"industry interval ends before it starts: {instrument}"
                )
            if seen and (previous_end is None or start <= previous_end):
                raise ContractError(f"overlapping industry intervals: {instrument}")
            seen = True
            previous_end = end
    return frame.reset_index(drop=True)


def build_industry_intervals(
    source_root: Path | str,
) -> tuple[pd.DataFrame, list[dict[str, Any]], dict[str, Any]]:
    """Read the pinned SW2021 catalog and member histories into effective intervals."""
    dependencies = TushareDependencyStore(source_root)
    catalog_snapshot = _latest_exact_snapshot(
        dependencies, "index_classify", _INDUSTRY_QUERY
    )
    if catalog_snapshot is None:
        raise ContractError("SW2021 L3 industry catalog snapshot is unavailable")
    catalog_manifest, catalog = dependencies.read_frame(
        catalog_snapshot["generation_id"], dataset="index_classify"
    )
    if catalog_manifest.get("query") != _INDUSTRY_QUERY:
        raise ContractError("SW2021 L3 industry catalog query changed during readback")
    if {"index_code", "industry_name", "level"} - set(catalog):
        raise ContractError("SW2021 L3 industry catalog lacks required fields")
    catalog = catalog.loc[catalog["level"].astype(str).eq("L3")]
    if catalog.empty or catalog["index_code"].duplicated().any():
        raise ContractError("SW2021 L3 industry catalog is empty or duplicated")
    names = dict(zip(
        catalog["index_code"].astype(str),
        catalog["industry_name"].astype(str),
    ))

    frames: list[pd.DataFrame] = []
    unmappable_rows = 0
    unmappable_codes: set[str] = set()
    bindings: list[dict[str, Any]] = [{
        "dataset": "index_classify",
        "query": _INDUSTRY_QUERY,
        "generation_id": catalog_manifest["generation_id"],
        "data_checksum_sha256": catalog_manifest["data_artifact"]["checksum_sha256"],
        "source_fetched_at": catalog_manifest["source_fetched_at"],
        "row_count": catalog_manifest["row_count"],
    }]
    for index_code in sorted(names):
        for is_new in ("Y", "N"):
            query = {"l3_code": index_code, "is_new": is_new}
            snapshot = _latest_exact_snapshot(dependencies, "index_member_all", query)
            if snapshot is None:
                raise ContractError(
                    f"SW2021 industry membership snapshot is unavailable: {query}"
                )
            manifest, frame = dependencies.read_frame(
                snapshot["generation_id"], dataset="index_member_all"
            )
            if manifest.get("query") != query:
                raise ContractError(
                    f"SW2021 industry membership query changed during readback: {query}"
                )
            if {"ts_code", "l3_code", "l3_name", "in_date", "out_date"} - set(frame):
                raise ContractError(
                    f"SW2021 industry membership lacks required fields: {query}"
                )
            bindings.append({
                "dataset": "index_member_all",
                "query": query,
                "generation_id": manifest["generation_id"],
                "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
                "source_fetched_at": manifest["source_fetched_at"],
                "row_count": manifest["row_count"],
            })
            if frame.empty:
                continue
            non_null_codes = frame["l3_code"].dropna().astype(str)
            if not non_null_codes.eq(index_code).all():
                raise ContractError(
                    f"SW2021 industry membership contains another index: {query}"
                )
            def try_instrument(value: object) -> str | None:
                try:
                    return _instrument(value)
                except ContractError:
                    return None

            instruments = frame["ts_code"].map(try_instrument)
            unmappable = instruments.isna()
            unmappable_rows += int(unmappable.sum())
            unmappable_codes.update(
                frame.loc[unmappable, "ts_code"].dropna().astype(str)
            )
            normalized = pd.DataFrame({
                "instrument": instruments,
                "industry": frame["l3_name"],
                "l3_code": frame["l3_code"].astype(str),
                "in_date": frame["in_date"],
                "out_date": frame["out_date"],
                "member_snapshot_generation_id": manifest["generation_id"],
            }, index=frame.index).loc[~unmappable].copy()
            if (
                normalized["industry"].isna().any()
                or not normalized["industry"].astype(str).str.strip().ne("").all()
            ):
                raise ContractError(
                    f"SW2021 industry membership has an empty industry name: {query}"
                )
            normalized["industry"] = normalized["industry"].astype(str).str.strip()
            # Y and N partition snapshots repeat the effective history. The exact
            # economics deduplicate; the generation remains in the source bindings.
            normalized = normalized.drop(columns=["member_snapshot_generation_id"])
            normalized = normalized.drop_duplicates()
            frames.append(normalized)
    intervals = pd.concat(frames, ignore_index=True)
    conflicting_names = intervals.groupby(
        ["instrument", "l3_code", "in_date", "out_date"], dropna=False
    )["industry"].nunique()
    if (conflicting_names > 1).any():
        raise ContractError("SW2021 industry membership conflicts on names")
    intervals = intervals.drop_duplicates().reset_index(drop=True)
    intervals["member_snapshot_generation_id"] = (
        "deduplicated:" + sha256_json({
            "industry_rows": int(len(intervals)),
            "catalog_generation": catalog_manifest["generation_id"],
        })
    )
    diagnostics = {
        "unmappable_industry_rows": unmappable_rows,
        "unmappable_industry_provider_codes": sorted(unmappable_codes),
    }
    return _validate_industry_intervals(intervals), bindings, diagnostics


def _industry_for_session(
    basics: pd.DataFrame,
    intervals: pd.DataFrame,
    decision_day: date,
) -> pd.DataFrame:
    left = basics[["instrument"]].copy()
    left["_decision_date"] = pd.Timestamp(decision_day).as_unit("ns")
    right = intervals.copy()
    right["_in_date"] = pd.to_datetime(right["in_date"]).astype("datetime64[ns]")
    right["_out_date"] = pd.to_datetime(
        right["out_date"], errors="coerce"
    ).astype("datetime64[ns]")
    mapped = pd.merge_asof(
        left.sort_values(["_decision_date", "instrument"], kind="mergesort"),
        right.sort_values(["_in_date", "instrument"], kind="mergesort"),
        left_on="_decision_date",
        right_on="_in_date",
        by="instrument",
        direction="backward",
        allow_exact_matches=True,
    )
    active = mapped["_out_date"].isna() | (
        mapped["_decision_date"] <= mapped["_out_date"]
    )
    return mapped.loc[
        active & mapped["industry"].notna(),
        ["instrument", "industry"],
    ].reset_index(drop=True)


def build_tushare_industry_exposure_panel(
    *,
    source_root: Path | str,
    bars_root: Path | str,
    start_date: date | None = None,
    end_date: date | None = None,
) -> TushareExposurePanelBundle:
    """Build a lagged full-market diagnostic panel with SW2021 industry controls."""
    sessions, all_calendar_bindings = _canonical_calendar(Path(bars_root))
    if len(sessions) < 2:
        raise ContractError("exposure panel construction needs at least two governed sessions")
    if start_date is not None and start_date not in sessions:
        raise ContractError("exposure panel start date is not in the governed calendar")
    if end_date is not None and end_date not in sessions:
        raise ContractError("exposure panel end date is not in the governed calendar")
    if start_date is not None and end_date is not None and end_date < start_date:
        raise ContractError("exposure panel end precedes start")
    target_sessions = [
        (sessions[index - 1], sessions[index])
        for index in range(1, len(sessions))
        if (start_date is None or sessions[index] >= start_date)
        and (end_date is None or sessions[index] <= end_date)
    ]
    if not target_sessions:
        raise ContractError("exposure panel window contains no decision sessions")

    dependencies = TushareDependencyStore(source_root)
    source_map = _latest_daily_snapshot_map(dependencies, "daily_basic")
    required_source_days = {source for source, _ in target_sessions}
    missing = sorted(required_source_days - set(source_map))
    if missing:
        raise ContractError(
            "daily_basic lacks exact prior-session snapshots: "
            f"{[day.isoformat() for day in missing[:5]]}"
        )
    intervals, industry_bindings, industry_diagnostics = build_industry_intervals(
        source_root
    )

    frames: list[pd.DataFrame] = []
    daily_basic_bindings: list[dict[str, Any]] = []
    invalid_basic_rows = 0
    derived_turnover_rate_f_keys: list[dict[str, Any]] = []
    missing_industry_rows = 0
    for source_day, decision_day in target_sessions:
        snapshot = source_map[source_day]
        basics = _read_raw_partition(
            dependencies,
            snapshot,
            dataset="daily_basic",
            expected_day=source_day,
        )
        required = {
            "total_mv", "turnover_rate_f", "turnover_rate",
            "total_share", "float_share", "free_share",
        }
        if required - set(basics):
            raise ContractError(
                f"daily_basic lacks exposure fields: {sorted(required - set(basics))}"
            )
        basics["instrument"] = basics["ts_code"].map(_instrument)
        if basics["instrument"].duplicated().any():
            raise ContractError(
                f"daily_basic instrument keys collide on {source_day.isoformat()}"
            )
        basics["total_mv"] = _number_column(basics, "total_mv")
        for field in (
            "turnover_rate_f", "turnover_rate",
            "total_share", "float_share", "free_share",
        ):
            basics[field] = _number_column(basics, field)
        basics["turnover_rate_f"], derived = _derive_missing_free_float_turnover(basics)
        for row in basics.loc[derived].itertuples(index=False):
            derived_turnover_rate_f_keys.append({
                "instrument": row.instrument,
                "source_date": source_day.isoformat(),
                "turnover_rate": float(row.turnover_rate),
                "total_share": float(row.total_share),
                "float_share": float(row.float_share),
                "free_share": float(row.free_share),
                "derived_turnover_rate_f": float(row.turnover_rate_f),
            })
        invalid = ~(
            basics["total_mv"].gt(0)
            & basics["turnover_rate_f"].ge(0)
        )
        invalid_basic_rows += int(invalid.sum())
        basics = basics.loc[~invalid, ["instrument", "total_mv", "turnover_rate_f"]]
        with_industry = _industry_for_session(basics, intervals, decision_day)
        missing_industry_rows += int(len(basics) - len(with_industry))
        basics = basics.merge(
            with_industry,
            on="instrument",
            how="inner",
            sort=False,
            validate="one_to_one",
        )
        if basics.empty:
            raise ContractError(
                f"exposure panel has no sector-classified instruments on {decision_day}"
            )
        frames.append(pd.DataFrame({
            "instrument": basics["instrument"],
            "datetime": decision_day.isoformat(),
            "industry": basics["industry"],
            "market_cap": basics["total_mv"] * 10_000.0,
            "liquidity": basics["turnover_rate_f"],
            "available_at": datetime.combine(
                decision_day, time(9, 0), tzinfo=_SHANGHAI
            ).isoformat(),
        }))
        daily_basic_bindings.append({
            "dataset": "daily_basic",
            "trade_date": source_day.isoformat(),
            "generation_id": snapshot["generation_id"],
            "data_checksum_sha256": snapshot["data_artifact"]["checksum_sha256"],
            "source_fetched_at": snapshot["source_fetched_at"],
            "row_count": snapshot["row_count"],
        })

    exposures = pd.concat(frames, ignore_index=True).sort_values(
        ["datetime", "instrument"], kind="mergesort"
    ).reset_index(drop=True)
    exposures = normalize_exposure_panel(
        exposures, ["industry", "market_cap", "liquidity"]
    )
    used_dates = {day.isoformat() for pair in target_sessions for day in pair}
    calendar_bindings = [
        item for item in all_calendar_bindings if item["session_date"] in used_dates
    ]
    manifest: dict[str, Any] = {
        "record_version": 1,
        "kind": "tushare_industry_exposure_panel_input",
        "taxonomy": "SW2021",
        "availability_rule": (
            "session t uses prior-session daily_basic and the SW2021 effective "
            "industry interval, declared available at t 09:00 Asia/Shanghai"
        ),
        "market_cap_field": "daily_basic.total_mv*10000",
        "market_cap_unit": "CNY",
        "liquidity_field": "daily_basic.turnover_rate_f",
        "liquidity_derivation_policy": (
            "derive null turnover_rate_f as "
            "turnover_rate*float_share/free_share only when all inputs are finite, "
            "turnover_rate>=0, free_share>0, free_share<=float_share<=total_share"
        ),
        "derived_turnover_rate_f_rows": len(derived_turnover_rate_f_keys),
        "derived_turnover_rate_f_keys": derived_turnover_rate_f_keys,
        "strict_pit_eligible": False,
        "historical_vendor_vintage_verified": False,
        "coverage_start_date": target_sessions[0][1].isoformat(),
        "coverage_end_date": target_sessions[-1][1].isoformat(),
        "sessions": len(target_sessions),
        "rows": int(len(exposures)),
        "panel_instruments": int(exposures["instrument"].nunique()),
        "missing_or_invalid_basic_rows": invalid_basic_rows,
        "missing_industry_rows": missing_industry_rows,
        **industry_diagnostics,
        "calendar_sessions": calendar_bindings,
        "source_snapshots": sorted(
            [*daily_basic_bindings, *industry_bindings],
            key=lambda item: (
                str(item.get("trade_date", item.get("query"))),
                item["dataset"],
                item["generation_id"],
            ),
        ),
    }
    manifest["manifest_digest_sha256"] = sha256_json(manifest)
    manifest["created_at"] = datetime.now(timezone.utc).isoformat()
    return TushareExposurePanelBundle(exposures=exposures, manifest=manifest)
