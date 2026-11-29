"""Tests for reproducible retrospective market-state maps."""
from __future__ import annotations

import json

import pandas as pd
import pytest

from uq.contracts.gate_contracts import sha256_json
from uq.errors import ContractError
from uq.evaluation.market_regime import (
    MarketRegimeStore,
    classify_market_regimes,
    read_market_regime_evaluation_inputs,
)


def _prices() -> pd.DataFrame:
    dates = ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07"]
    closes = [
        [100.0, 100.0, 100.0],
        [102.0, 101.0, 100.0],
        [101.0, 98.0, 99.0],
        [101.0, 98.0, 99.0],
    ]
    return pd.DataFrame([
        {
            "session_date": day,
            "instrument": f"00000{index}.XSHE",
            "close": close,
            "adj_factor": 2.0,
            "status": "trading",
        }
        for day, row in zip(dates, closes)
        for index, close in enumerate(row, start=1)
    ])


def _document() -> dict:
    daily, regimes = classify_market_regimes(
        _prices(),
        calendar_dates=["2025-01-03", "2025-01-06", "2025-01-07"],
        sideways_return_threshold=0.002,
        minimum_paired_instruments=3,
    )
    digest = "a" * 64
    document = {
        "record_version": 1,
        "kind": "market_regime_map",
        "publication_scope": "diagnostic_only_retrospective_market_state",
        "window_start": "2025-01-03",
        "window_end": "2025-01-07",
        "session_count": 3,
        "classification": {
            "method": "cross_sectional_median_adjusted_close_return",
            "return_basis": "raw_close_times_adj_factor",
            "sideways_abs_threshold": 0.002,
            "minimum_paired_instruments": 3,
        },
        "source_bindings": {
            "benchmark_weight_panel": {
                "generation_id": digest,
                "manifest_digest_sha256": digest,
                "scheme": "equal_weight",
            },
            "benchmark_result": {
                "generation_id": digest,
                "manifest_digest_sha256": digest,
            },
            "calendar": {
                "generation_id": digest,
                "checksum_sha256": digest,
            },
            "target_price_window": {
                "family": "bars_daily_v2",
                "window_start": "2025-01-03",
                "window_end": "2025-01-07",
                "set_digest_sha256": digest,
                "member_count": 3,
            },
            "warmup_price_window": {
                "family": "bars_daily_v2",
                "window_start": "2025-01-02",
                "window_end": "2025-01-02",
                "set_digest_sha256": digest,
                "member_count": 1,
            },
        },
        "daily": daily,
        "regimes": regimes,
        "summary": {
            "up": 1,
            "down": 1,
            "sideways": 1,
            "all_three_states_covered": True,
        },
        "generation_id": sha256_json({
            "record_version": 1,
            "kind": "market_regime_map",
            "publication_scope": "diagnostic_only_retrospective_market_state",
            "window_start": "2025-01-03",
            "window_end": "2025-01-07",
            "session_count": 3,
            "classification": {
                "method": "cross_sectional_median_adjusted_close_return",
                "return_basis": "raw_close_times_adj_factor",
                "sideways_abs_threshold": 0.002,
                "minimum_paired_instruments": 3,
            },
            "source_bindings": {
                "benchmark_weight_panel": {
                    "generation_id": digest,
                    "manifest_digest_sha256": digest,
                    "scheme": "equal_weight",
                },
                "benchmark_result": {
                    "generation_id": digest,
                    "manifest_digest_sha256": digest,
                },
                "calendar": {
                    "generation_id": digest,
                    "checksum_sha256": digest,
                },
                "target_price_window": {
                    "family": "bars_daily_v2",
                    "window_start": "2025-01-03",
                    "window_end": "2025-01-07",
                    "set_digest_sha256": digest,
                    "member_count": 3,
                },
                "warmup_price_window": {
                    "family": "bars_daily_v2",
                    "window_start": "2025-01-02",
                    "window_end": "2025-01-02",
                    "set_digest_sha256": digest,
                    "member_count": 1,
                },
            },
            "daily": daily,
            "regimes": regimes,
            "summary": {
                "up": 1,
                "down": 1,
                "sideways": 1,
                "all_three_states_covered": True,
            },
        }),
    }
    return document


def test_market_regimes_use_adjusted_close_and_prior_session():
    daily, regimes = classify_market_regimes(
        _prices(),
        calendar_dates=["2025-01-03", "2025-01-06", "2025-01-07"],
        sideways_return_threshold=0.002,
        minimum_paired_instruments=3,
    )

    assert [row["prior_session_date"] for row in daily] == [
        "2025-01-02",
        "2025-01-03",
        "2025-01-06",
    ]
    assert regimes == {
        "2025-01-03": "up",
        "2025-01-06": "down",
        "2025-01-07": "sideways",
    }


def test_market_regimes_apply_adjustment_factors_and_exclude_non_trading_rows():
    observations = []
    for day, factor, close in (
        ("2025-01-02", 1.0, 100.0),
        ("2025-01-03", 2.0, 100.0),
        ("2025-01-06", 2.0, 100.0),
        ("2025-01-07", 2.0, 90.0),
    ):
        observations.extend({
            "session_date": day,
            "instrument": f"00000{index}.XSHE",
            "close": close,
            "adj_factor": factor,
            "status": "trading",
        } for index in range(1, 4))
    observations.append({
        "session_date": "2025-01-07",
        "instrument": "000004.XSHE",
        "close": 1.0,
        "adj_factor": 50.0,
        "status": "suspended",
    })

    daily, regimes = classify_market_regimes(
        pd.DataFrame(observations),
        calendar_dates=["2025-01-03", "2025-01-06", "2025-01-07"],
        sideways_return_threshold=0.002,
        minimum_paired_instruments=3,
    )

    assert daily[0]["median_adjusted_return"] == pytest.approx(1.0)
    assert daily[-1]["paired_instrument_count"] == 3
    assert regimes == {
        "2025-01-03": "up",
        "2025-01-06": "sideways",
        "2025-01-07": "down",
    }


def test_market_regime_store_publishes_and_reads_with_binding(tmp_path):
    document = _document()
    store = MarketRegimeStore(tmp_path)

    published = store.publish(document)
    restored = store.read(published["generation_id"])
    regimes, binding = read_market_regime_evaluation_inputs(
        tmp_path,
        published["generation_id"],
        start="2025-01-03",
        end="2025-01-07",
    )

    assert restored == published
    assert regimes == document["regimes"]
    assert binding["generation_id"] == document["generation_id"]
    assert binding["regimes_checksum_sha256"] == sha256_json(document["regimes"])


def test_market_regime_reader_requires_the_exact_evaluation_window(tmp_path):
    document = _document()
    published = MarketRegimeStore(tmp_path).publish(document)

    with pytest.raises(ContractError, match="evaluation window"):
        read_market_regime_evaluation_inputs(
            tmp_path,
            published["generation_id"],
            start="2025-01-03",
            end="2025-01-06",
        )


def test_market_regime_store_refuses_tampered_label(tmp_path):
    document = _document()
    store = MarketRegimeStore(tmp_path)
    published = store.publish(document)
    path = (
        tmp_path
        / "market_regimes"
        / f"generation={published['generation_id']}"
        / "manifest.json"
    )
    tampered = json.loads(path.read_text(encoding="utf-8"))
    tampered["daily"][0]["regime"] = "sideways"
    path.write_text(json.dumps(tampered), encoding="utf-8")

    with pytest.raises(ContractError, match="identity mismatch"):
        store.read(published["generation_id"])


def test_market_regimes_fail_closed_on_insufficient_pairs():
    with pytest.raises(ContractError, match="paired instruments"):
        classify_market_regimes(
            _prices(),
            calendar_dates=["2025-01-03", "2025-01-06", "2025-01-07"],
            sideways_return_threshold=0.002,
            minimum_paired_instruments=4,
        )
