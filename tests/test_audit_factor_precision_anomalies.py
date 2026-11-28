"""Tiny factor edits require an unchanged raw price chain."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from scripts.audit_factor_precision_anomalies import (
    audit_factor_precision_window, validate_precision_candidate,
)
from uq.contracts.artifacts import QualityReportStore
from uq.contracts.canonical_v2 import CanonicalV2Store, file_sha256_bytes
from uq.contracts.schema import load_schema
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


def _inputs():
    candidate = {
        "instrument": "000009.XSHE",
        "previous_bar_date": "2023-05-31",
        "current_bar_date": "2023-06-01",
        "factor_delta": -0.001,
        "prior_close": 12.09,
        "current_daily_pre_close": 12.09,
    }
    return (
        candidate,
        {"adj_factor": 1.002},
        {"adj_factor": 1.001},
        {"ts_code": "000009.SZ", "close": 12.09},
        {"ts_code": "000009.SZ", "pre_close": 12.09},
    )


def test_matching_tiny_edit_is_scoped_not_approved_as_an_event():
    candidate, previous_bar, current_bar, previous_raw, current_raw = _inputs()
    result = validate_precision_candidate(
        candidate, previous_bar, current_bar, previous_raw, current_raw
    )
    assert result["factor_delta"] == "-0.001"


def test_changed_raw_price_or_large_factor_edit_is_rejected():
    candidate, previous_bar, current_bar, previous_raw, current_raw = _inputs()
    current_raw["pre_close"] = 12.1
    try:
        validate_precision_candidate(
            candidate, previous_bar, current_bar, previous_raw, current_raw
        )
    except ContractError:
        pass
    else:
        raise AssertionError("changed raw price chain was accepted")

    candidate, previous_bar, current_bar, previous_raw, current_raw = _inputs()
    current_bar["adj_factor"] = 1.01
    try:
        validate_precision_candidate(
            candidate, previous_bar, current_bar, previous_raw, current_raw
        )
    except ContractError:
        pass
    else:
        raise AssertionError("large factor edit was accepted")


def test_complete_window_scan_finds_only_unchanged_raw_price_precision_edits(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bars"
    schema = load_schema("config/schemas/bars_daily.v2.yaml")
    canonical = CanonicalV2Store(root)
    reports = QualityReportStore()
    raw_store = TushareDependencyStore(root)
    sessions = [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")]
    for session, factor in zip(sessions, (10., 10.0005)):
        frame = pd.DataFrame([{
            "instrument": "000998.XSHE",
            "session_date": session,
            "open": 10., "high": 10.2, "low": 9.9, "close": 10.,
            "volume": 1000., "amount": 10000., "status": "trading",
            "limit_up": 11., "limit_down": 9., "adj_factor": factor,
        }])
        generation = canonical.prepare_generation(
            schema, session.date(), frame, {}, {},
        )
        report = reports.save(root, {
            "report_version": 1,
            "binding_type": "canonical_v2",
            "bound_generation_id": generation,
            "policy": "reject_all",
            "status": "passed",
            "checks": [{
                "name": "coverage", "threshold": 0, "observed": 0,
                "level": "error", "result": "passed",
            }],
            "errors": [],
            "warnings": [],
        })
        canonical.publish(
            schema, session.date(), frame, {}, {},
            quality_checksum=file_sha256_bytes((report / "report.json").read_bytes()),
        )
        raw_store.publish(
            "daily",
            query={
                "fields": (
                    "ts_code,trade_date,open,high,low,close,pre_close,vol,amount"
                ),
                "trade_date": session.strftime("%Y%m%d"),
            },
            source_fetched_at=datetime(2026, 11, 29, tzinfo=timezone.utc),
            frame=pd.DataFrame([{
                "ts_code": "000998.SZ",
                "trade_date": session.strftime("%Y%m%d"),
                "open": 10., "high": 10.2, "low": 9.9, "close": 10.,
                "pre_close": 10., "vol": 1000., "amount": 10000.,
            }]),
        )
    dividend_root = tmp_path / "dividends"
    (dividend_root / "dividend_events").mkdir(parents=True)
    report = audit_factor_precision_window(
        canonical_root=root,
        raw_root=root,
        dividend_root=dividend_root,
        start=sessions[0].date(),
        end=sessions[1].date(),
    )
    assert report["candidate_count"] == 1
    assert report["precision_change_allowlist"][0]["instrument"] == "000998.XSHE"
    assert report["candidate_date_counts"] == {"2024-01-03": 1}
