"""Retrospective canonical publication stays source-bound and diagnostic only."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from scripts import publish_historical_canonical_diagnostic as publisher
from uq.contracts.gate_contracts import sha256_json
from uq.errors import ContractError


def test_normalize_raw_units_nulls_and_suspension():
    frames = {
        "daily": pd.DataFrame({
            "ts_code": ["600000.SH", "920001.BJ"], "trade_date": ["20220104"] * 2,
            "open": [10.0, 8.0], "high": [11.0, 8.0], "low": [9.0, 8.0],
            "close": [10.0, 8.0], "vol": [10.0, 0.0], "amount": [20.0, 0.0],
        }),
        "adj_factor": pd.DataFrame({
            "ts_code": ["600000.SH"], "trade_date": ["20220104"],
            "adj_factor": [1.25],
        }),
        "stk_limit": pd.DataFrame({
            "ts_code": ["600000.SH", "920001.BJ"], "trade_date": ["20220104"] * 2,
            "up_limit": [11.0, 99999.99], "down_limit": [9.0, 0.0],
        }),
        "suspend_d": pd.DataFrame({
            "ts_code": ["920001.BJ"], "trade_date": ["20220104"],
            "suspend_type": ["S"],
        }),
    }
    result = publisher._normalized_day(frames).set_index("instrument")
    assert result.loc["600000.XSHG", "volume"] == 1000.0
    assert result.loc["600000.XSHG", "amount"] == 20000.0
    assert result.loc["600000.XSHG", "adj_factor"] == 1.25
    assert result.loc["920001.XBSE", "status"] == "suspended"
    assert pd.isna(result.loc["920001.XBSE", "adj_factor"])
    assert pd.isna(result.loc["920001.XBSE", "limit_up"])
    assert pd.isna(result.loc["920001.XBSE", "limit_down"])


def test_full_preflight_refuses_later_bad_day_before_publication(tmp_path: Path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    audit = {
        "kind": "tushare_factor_source_coverage_audit", "record_version": 6,
        "year": 2022, "session_count": 2, "source_root": str(source),
        "historical_vintage_verified": False, "strict_pit_eligible": False,
        "daily_coverage": [
            {"session_date": "2022-01-04"}, {"session_date": "2022-01-05"},
        ],
    }
    audit["generation_id"] = sha256_json(audit)
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    monkeypatch.setattr(publisher, "_reports", lambda *args: {})
    visited: list[str] = []

    def fake_day(store, rows, day, schema):
        visited.append(day)
        if day == "2022-01-05":
            raise ContractError("bad second session")
        return pd.DataFrame(), {}

    monkeypatch.setattr(publisher, "_day", fake_day)
    output = tmp_path / "out"
    with pytest.raises(ContractError, match="bad second session"):
        publisher.publish_year(
            source_root=source, audit_path=audit_path, output_root=output,
            preflight_only=False,
        )
    assert visited == ["2022-01-04", "2022-01-05"]
    assert not output.exists()


def test_snapshot_refuses_fetch_binding_drift_before_normalization():
    class Store:
        def read_frame(self, generation, *, dataset):
            assert generation == "a" * 64 and dataset == "adj_factor"
            return ({
                "query": {"trade_date": "20220104"}, "row_count": 1,
                "data_artifact": {"checksum_sha256": "b" * 64},
            }, pd.DataFrame({
                "ts_code": ["600000.SH"], "trade_date": ["20220104"],
                "adj_factor": [1.0],
            }))

    row = {
        "generation_id": "a" * 64, "query": {"trade_date": "20220104"},
        "row_count": 1, "data_checksum_sha256": "c" * 64,
    }
    with pytest.raises(ContractError, match="does not match fetch report"):
        publisher._snapshot(Store(), "adj_factor", row, "2022-01-04")
