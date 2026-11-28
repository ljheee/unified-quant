"""Diagnostic execution facts distinguish prior close from limit reference."""

from __future__ import annotations

import datetime as dt

import pandas as pd

from scripts.build_diagnostic_execution_facts import build_day_facts


def test_build_day_facts_uses_raw_preclose_and_carries_absent_close():
    day = dt.date(2023, 1, 3)
    bars = pd.DataFrame([{
        "instrument": "600000.XSHG", "status": "trading", "close": 10.0,
        "limit_up": 11.0, "limit_down": 9.0,
    }])
    raw = pd.DataFrame([{
        "ts_code": "600000.SH", "pre_close": 9.8,
    }])
    active = {"600519.XSHG"}
    previous_close = {"600000.XSHG": 9.7, "600519.XSHG": 100.0}
    facts = build_day_facts(
        day=day,
        bars=bars,
        raw=raw,
        active=active,
        previous_close=previous_close,
        instruments={"600000.XSHG", "600519.XSHG"},
    ).set_index("instrument")
    assert facts.loc["600000.XSHG", "raw_previous_close"] == 9.7
    assert facts.loc["600000.XSHG", "limit_reference_price"] == 9.8
    assert bool(facts.loc["600519.XSHG", "suspended"]) is True
    assert facts.loc["600519.XSHG", "raw_previous_close"] == 100.0
    assert previous_close["600000.XSHG"] == 10.0


def test_build_day_facts_rejects_missing_prior_close():
    day = dt.date(2023, 1, 3)
    bars = pd.DataFrame(columns=["instrument", "status", "close", "limit_up", "limit_down"])
    raw = pd.DataFrame(columns=["ts_code", "pre_close"])
    try:
        build_day_facts(
            day=day,
            bars=bars,
            raw=raw,
            active={"600000.XSHG"},
            previous_close={},
            instruments={"600000.XSHG"},
        )
    except Exception as exc:
        assert "prior close" in str(exc)
    else:
        raise AssertionError("missing prior close was accepted")
