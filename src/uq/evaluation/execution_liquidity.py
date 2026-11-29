"""Retrospective minute-liquidity calibration without claiming market truth."""
from __future__ import annotations

import math
from datetime import date
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd

from ..contracts.gate_contracts import validate_contract
from ..errors import ContractError


_REQUIRED_MINUTE_COLUMNS = {
    "instrument",
    "session_date",
    "minute_index",
    "price",
    "volume",
}


def _finite_nonnegative(value: Any, label: str) -> float:
    if isinstance(value, (bool, np.bool_)) or not isinstance(
        value, (int, float, np.number)
    ):
        raise ContractError(f"{label} must be numeric")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ContractError(f"{label} must be finite and nonnegative")
    return result


def minute_liquidity_observation(
    minute_rows: pd.DataFrame,
    *,
    instrument: str,
    session_date: str,
    canonical_daily_volume: float,
    decision_daily_volume: float | None = None,
    opening_windows: Iterable[int] = (5, 15, 30),
    volume_tolerance: float = 0.0001,
) -> dict[str, Any]:
    """Validate one full TDX session and summarize opening-window liquidity."""
    if not isinstance(minute_rows, pd.DataFrame) or minute_rows.empty:
        raise ContractError("minute liquidity rows must be a nonempty DataFrame")
    if _REQUIRED_MINUTE_COLUMNS - set(minute_rows.columns):
        raise ContractError("minute liquidity rows lack required columns")
    try:
        day = date.fromisoformat(session_date)
    except (TypeError, ValueError) as exc:
        raise ContractError("minute liquidity session must be an ISO date") from exc
    if day.isoformat() != session_date:
        raise ContractError("minute liquidity session must be canonical")
    if not isinstance(instrument, str) or not instrument:
        raise ContractError("minute liquidity instrument is invalid")
    if not isinstance(volume_tolerance, (int, float)) or isinstance(
        volume_tolerance, (bool, np.bool_)
    ):
        raise ContractError("minute liquidity volume tolerance must be numeric")
    tolerance = float(volume_tolerance)
    if not math.isfinite(tolerance) or not 0 <= tolerance <= 0.01:
        raise ContractError("minute liquidity volume tolerance is invalid")
    windows = list(opening_windows)
    if (
        not windows
        or windows != sorted(set(windows))
        or any(type(value) is not int or not 1 <= value <= 240 for value in windows)
    ):
        raise ContractError("opening minute windows must be unique, ordered and in 1..240")
    frame = minute_rows.copy()
    if set(frame["instrument"].astype(str)) != {instrument}:
        raise ContractError("minute liquidity instrument differs across rows")
    if set(frame["session_date"].astype(str)) != {session_date}:
        raise ContractError("minute liquidity session differs across rows")
    if len(frame) != 240:
        raise ContractError("minute liquidity requires exactly 240 session rows")
    try:
        indexes = frame["minute_index"].to_numpy(dtype=int)
    except (TypeError, ValueError) as exc:
        raise ContractError("minute liquidity index must be integer") from exc
    if not np.array_equal(indexes, np.arange(240)):
        raise ContractError("minute liquidity index must be unique and ordered 0..239")
    try:
        prices = frame["price"].to_numpy(dtype=float)
        volumes = frame["volume"].to_numpy(dtype=float)
    except (TypeError, ValueError) as exc:
        raise ContractError("minute liquidity price/volume must be numeric") from exc
    if (
        not np.isfinite(prices).all()
        or not np.isfinite(volumes).all()
        or (prices <= 0).any()
        or (volumes < 0).any()
    ):
        raise ContractError("minute liquidity contains invalid price or volume")
    daily_volume = _finite_nonnegative(canonical_daily_volume, "canonical daily volume")
    reference_volume = (
        daily_volume
        if decision_daily_volume is None
        else _finite_nonnegative(decision_daily_volume, "decision daily volume")
    )
    minute_volume = float(volumes.sum())
    if daily_volume <= 0:
        raise ContractError("canonical daily volume must be positive for calibration")
    if reference_volume <= 0:
        raise ContractError("decision daily volume must be positive for calibration")
    if abs(minute_volume - daily_volume) > max(daily_volume * tolerance, 100.0):
        raise ContractError("minute and canonical daily volumes disagree")
    opening_volume = {
        f"open_{window}m": float(volumes[:window].sum())
        for window in windows
    }
    opening_fraction = {
        f"open_{window}m_fraction": float(
            volumes[:window].sum() / reference_volume
        )
        for window in windows
    }
    returns = np.diff(prices) / prices[:-1]
    valid = volumes[1:] > 0
    dollar_volume = prices[1:] * volumes[1:]
    amihud = (
        float(
            np.mean(
                np.abs(returns[valid])
                / (dollar_volume[valid] / 1_000_000.0)
            )
        )
        if valid.any()
        else None
    )
    return {
        "instrument": instrument,
        "session_date": session_date,
        "canonical_daily_volume": daily_volume,
        "decision_daily_volume": reference_volume,
        "minute_volume": minute_volume,
        "volume_relative_error": abs(minute_volume - daily_volume) / daily_volume,
        **opening_volume,
        **opening_fraction,
        "minute_return_volatility": (
            float(np.std(returns, ddof=1)) if len(returns) > 1 else None
        ),
        "amihud_abs_return_per_million_cny": amihud,
        "zero_volume_minutes": int((volumes == 0).sum()),
    }


def calibrate_volume_capacity(
    observations: Iterable[Mapping[str, Any]],
    *,
    opening_minutes: int = 5,
    minute_participation_cap: float = 0.05,
    train_quantile: float = 0.05,
    validation_exceedance_limit: float = 0.15,
    minimum_samples_per_split: int = 30,
    current_volume_participation_cap: float = 0.05,
) -> dict[str, Any]:
    """Choose a conservative opening-window cap and validate it out of time.

    This is a transparent sample-based pilot. It does not claim that every
    strategy order has been replayed, that impact is causal, or that the result
    certifies deployable market capacity.
    """
    if type(opening_minutes) is not int or not 1 <= opening_minutes <= 240:
        raise ContractError("opening minutes must be an integer in 1..240")
    for value, label in (
        (minute_participation_cap, "minute participation cap"),
        (train_quantile, "train quantile"),
        (validation_exceedance_limit, "validation exceedance limit"),
        (current_volume_participation_cap, "current volume participation cap"),
    ):
        if isinstance(value, (bool, np.bool_)) or not isinstance(
            value, (int, float, np.number)
        ):
            raise ContractError(f"{label} must be numeric")
        if not math.isfinite(float(value)) or not 0 < float(value) <= 1:
            raise ContractError(f"{label} must lie in (0, 1]")
    if type(minimum_samples_per_split) is not int or minimum_samples_per_split < 1:
        raise ContractError("minimum samples per split must be a positive integer")
    train: list[Mapping[str, Any]] = []
    validation: list[Mapping[str, Any]] = []
    key = f"open_{opening_minutes}m_fraction"
    for row in observations:
        split = row.get("split")
        fraction = row.get(key)
        if split not in {"train", "validation"}:
            raise ContractError("liquidity observation split must be train or validation")
        if (
            isinstance(fraction, (bool, np.bool_))
            or not isinstance(fraction, (int, float, np.number))
            or not math.isfinite(float(fraction))
            or not 0 < float(fraction) <= 1
        ):
            raise ContractError(f"liquidity observation {key} is invalid")
        (train if split == "train" else validation).append(row)
    if (
        len(train) < minimum_samples_per_split
        or len(validation) < minimum_samples_per_split
    ):
        raise ContractError(
            "liquidity calibration needs the declared minimum samples in both splits"
        )
    train_fraction = float(train_quantile)
    quantile_values = np.asarray(
        [float(row[key]) for row in train], dtype=float
    )
    modeled_limit = float(
        np.quantile(quantile_values, train_fraction, method="lower")
    )
    recommended = math.floor(
        modeled_limit * float(minute_participation_cap) * 10_000.0
    ) / 10_000.0
    recommended = max(0.0001, recommended)
    cap = min(float(current_volume_participation_cap), recommended)
    validation_exceedances = sum(
        cap > float(minute_participation_cap) * float(row[key]) + 1e-15
        for row in validation
    )
    validation_fraction = validation_exceedances / len(validation)
    passed = validation_fraction <= float(validation_exceedance_limit)
    return {
        "opening_minutes": opening_minutes,
        "minute_participation_cap": float(minute_participation_cap),
        "train_quantile": train_fraction,
        "minimum_samples_per_split": minimum_samples_per_split,
        "train_sample_count": len(train),
        "validation_sample_count": len(validation),
        "train_open_fraction_quantile": modeled_limit,
        "recommended_volume_participation_cap": recommended,
        "selected_volume_participation_cap": cap,
        "current_volume_participation_cap": float(current_volume_participation_cap),
        "validation_exceedance_count": validation_exceedances,
        "validation_exceedance_fraction": validation_fraction,
        "validation_exceedance_limit": float(validation_exceedance_limit),
        "capacity_pilot_passed": passed,
        "capacity_pilot_retrospectively_calibrated": passed,
        "market_capacity_certified": False,
        "impact_model_calibrated": False,
        "impact_model_status": (
            "not_calibrated_without_counterfactual_order_level_fills"
        ),
        "minute_timestamp_precision": "ordered_rows_no_timestamp",
        "historical_vendor_vintage_verified": False,
        "strict_pit_eligible": False,
    }


def validate_execution_liquidity_calibration(report: dict[str, Any]) -> None:
    """Validate the structural and non-certification invariants of a report."""
    validate_contract("execution_liquidity_calibration.v1.json", report)
    samples = report["samples"]
    split_counts = {
        split: sum(row["split"] == split for row in samples)
        for split in ("train", "validation")
    }
    if any(count == 0 for count in split_counts.values()):
        raise ContractError("execution liquidity report must contain both splits")
    for row in samples:
        if not 0 <= row["volume_relative_error"] <= 0.01:
            raise ContractError("execution liquidity sample volume differs")
        for window in (5, 15, 30):
            expected = (
                row[f"open_{window}m"] / row["decision_daily_volume"]
            )
            if not math.isclose(
                row[f"open_{window}m_fraction"],
                expected,
                rel_tol=0,
                abs_tol=1e-15,
            ):
                raise ContractError(
                    "execution liquidity opening fraction does not reconcile"
                )
    calibration = report["calibration"]
    if (
        calibration["train_sample_count"] != split_counts["train"]
        or calibration["validation_sample_count"] != split_counts["validation"]
        or calibration["selected_volume_participation_cap"]
        > calibration["current_volume_participation_cap"]
    ):
        raise ContractError("execution liquidity calibration counts or cap disagree")
    if (
        calibration["market_capacity_certified"] is not False
        or calibration["impact_model_calibrated"] is not False
    ):
        raise ContractError("liquidity pilot cannot claim certification")
