"""A universe reentry must expose stale execution prices, including first appearances."""

from __future__ import annotations

import pandas as pd
import pytest

from scripts.audit_execution_membership_reentry import _daily_prices, compare_reentries
from uq.errors import ContractError


def test_reentry_audit_separates_first_appearance_from_stale_returning_price() -> None:
    facts = pd.DataFrame([
        {"date": "2024-07-12", "instrument": "000070.XSHE",
         "raw_previous_close": 4.36, "limit_reference_price": 4.36},
        {"date": "2026-01-09", "instrument": "600000.XSHG",
         "raw_previous_close": 10.00, "limit_reference_price": 10.00},
        {"date": "2026-01-12", "instrument": "000070.XSHE",
         "raw_previous_close": 4.36, "limit_reference_price": 11.28},
        {"date": "2026-01-12", "instrument": "688282.XSHG",
         "raw_previous_close": 94.20, "limit_reference_price": 78.50},
    ])
    result = compare_reentries(
        previous_day="2026-01-09", target_day="2026-01-12",
        previous_members=pd.DataFrame({"instrument": ["600000.XSHG"]}),
        target_members=pd.DataFrame({"instrument": [
            "600000.XSHG", "000070.XSHE", "688282.XSHG",
        ]}),
        facts=facts,
        previous_daily={"000070.SZ": (12.53, 12.00), "688282.SH": (62.80, 60.00)},
        target_daily={"000070.SZ": (13.17, 12.53), "688282.SH": (94.20, 62.80)},
    )
    assert result["summary"] == {
        "new_member_count": 2,
        "first_observation_count": 1,
        "returning_count": 1,
        "missing_fact_count": 0,
        "missing_previous_daily_count": 0,
        "missing_target_daily_count": 0,
        "raw_prior_mismatch_count": 2,
        "reference_mismatch_count": 2,
        "source_exdate_difference_count": 0,
    }
    assert result["rows"][0]["fact_kind"] == "returning"
    assert result["rows"][0]["previous_daily_close_cny"] == 12.53
    assert result["rows"][1]["fact_kind"] == "first_observation"


def test_reentry_audit_reports_missing_source_instead_of_treating_it_as_suspension() -> None:
    result = compare_reentries(
        previous_day="2026-01-09", target_day="2026-01-12",
        previous_members=pd.DataFrame({"instrument": ["600000.XSHG"]}),
        target_members=pd.DataFrame({"instrument": ["600000.XSHG", "000070.XSHE"]}),
        facts=pd.DataFrame([
            {"date": "2026-01-09", "instrument": "600000.XSHG",
             "raw_previous_close": 10.00, "limit_reference_price": 10.00},
            {"date": "2026-01-12", "instrument": "000070.XSHE",
             "raw_previous_close": 4.36, "limit_reference_price": 4.36},
        ]),
        previous_daily={}, target_daily={},
    )
    assert result["summary"]["missing_previous_daily_count"] == 1
    assert result["summary"]["missing_target_daily_count"] == 1
    assert result["rows"][0]["raw_matches_previous_daily_close"] is None


def test_reentry_audit_rejects_snapshot_for_another_day() -> None:
    manifest = {"query": {"trade_date": "20260109",
                          "fields": "ts_code,trade_date,close,pre_close"}}
    frame = pd.DataFrame([{"ts_code": "000070.SZ", "trade_date": "20260112",
                           "close": 13.17, "pre_close": 12.53}])
    with pytest.raises(ContractError, match="invalid key"):
        _daily_prices("2026-01-09", manifest, frame)


def test_reentry_audit_rejects_a_nonadjacent_fact_session() -> None:
    with pytest.raises(ContractError, match="adjacent execution fact sessions"):
        compare_reentries(
            previous_day="2026-01-08", target_day="2026-01-12",
            previous_members=pd.DataFrame({"instrument": ["600000.XSHG"]}),
            target_members=pd.DataFrame({"instrument": ["600000.XSHG", "000070.XSHE"]}),
            facts=pd.DataFrame([
                {"date": "2026-01-09", "instrument": "600000.XSHG",
                 "raw_previous_close": 10.00, "limit_reference_price": 10.00},
                {"date": "2026-01-12", "instrument": "000070.XSHE",
                 "raw_previous_close": 4.36, "limit_reference_price": 4.36},
            ]),
            previous_daily={}, target_daily={},
        )
