"""Minute-liquidity capacity calibration boundaries."""
from __future__ import annotations

import pandas as pd
import pytest

from uq.errors import ContractError
from uq.evaluation.execution_liquidity import (
    calibrate_volume_capacity,
    minute_liquidity_observation,
)


def _minutes(volume: float = 1.0) -> pd.DataFrame:
    return pd.DataFrame({
        "instrument": ["000001.XSHE"] * 240,
        "session_date": ["2025-01-02"] * 240,
        "minute_index": range(240),
        "price": [10.0 + index / 10000 for index in range(240)],
        "volume": [volume * 2 if index < 5 else volume for index in range(240)],
    })


def test_minute_liquidity_reconciles_daily_volume_and_opening_fraction():
    observation = minute_liquidity_observation(
        _minutes(),
        instrument="000001.XSHE",
        session_date="2025-01-02",
        canonical_daily_volume=245.0,
        decision_daily_volume=200.0,
    )

    assert observation["minute_volume"] == 245.0
    assert observation["decision_daily_volume"] == 200.0
    assert observation["open_5m"] == 10.0
    assert observation["open_5m_fraction"] == pytest.approx(10 / 200)
    assert observation["volume_relative_error"] == 0


def test_minute_liquidity_refuses_missing_or_mismatched_sessions():
    with pytest.raises(ContractError, match="exactly 240"):
        minute_liquidity_observation(
            _minutes().iloc[:-1],
            instrument="000001.XSHE",
            session_date="2025-01-02",
            canonical_daily_volume=244.0,
        )
    with pytest.raises(ContractError, match="volumes disagree"):
        minute_liquidity_observation(
            _minutes(),
            instrument="000001.XSHE",
            session_date="2025-01-02",
            canonical_daily_volume=400.0,
        )


def test_capacity_pilot_uses_train_quantile_and_validates_out_of_time():
    observations = [
        {
            "split": "train",
            "open_5m_fraction": fraction,
        }
        for fraction in (0.03, 0.04, 0.05)
    ] + [
        {
            "split": "validation",
            "open_5m_fraction": fraction,
        }
        for fraction in (0.04, 0.06)
    ]

    result = calibrate_volume_capacity(
        observations,
        train_quantile=0.05,
        minimum_samples_per_split=2,
        validation_exceedance_limit=0.5,
    )

    assert result["train_open_fraction_quantile"] == 0.03
    assert result["recommended_volume_participation_cap"] == 0.0015
    assert result["selected_volume_participation_cap"] == 0.0015
    assert result["validation_exceedance_count"] == 0
    assert result["capacity_pilot_passed"] is True
    assert result["market_capacity_certified"] is False
    assert result["impact_model_calibrated"] is False


def test_capacity_pilot_fails_closed_when_validation_exceedances_are_too_high():
    observations = [
        {"split": "train", "open_5m_fraction": 0.04},
        {"split": "validation", "open_5m_fraction": 0.01},
    ]

    result = calibrate_volume_capacity(
        observations,
        minimum_samples_per_split=1,
        validation_exceedance_limit=0.5,
    )

    assert result["validation_exceedance_count"] == 1
    assert result["capacity_pilot_passed"] is False
    assert result["capacity_pilot_retrospectively_calibrated"] is False
    assert result["market_capacity_certified"] is False
