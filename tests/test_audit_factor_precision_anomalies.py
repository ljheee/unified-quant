"""Tiny factor edits require an unchanged raw price chain."""

from __future__ import annotations

from scripts.audit_factor_precision_anomalies import validate_precision_candidate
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
