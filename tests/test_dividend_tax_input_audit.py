"""Retrospective tax-input audit binds source bytes and keeps missing fields visible."""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from uq.backtest.dividend_tax_input_audit import audit_dividend_tax_inputs
from uq.contracts.dividend_events import DividendEventStore
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


def _row(day: str, **changes):
    row = {
        "ts_code": "688466.SH", "end_date": "20221231", "ann_date": day,
        "div_proc": "实施", "stk_div": 0.2, "stk_bo_rate": 0.2,
        "stk_co_rate": 0.0, "cash_div": None, "cash_div_tax": None,
        "record_date": "20230714", "ex_date": "20230717",
        "pay_date": None, "div_listdate": "20230717", "imp_ann_date": day,
    }
    row.update(changes)
    return row


def _publish(root, day: dt.date, *rows):
    DividendEventStore(root).publish(
        ann_date=day, source="tushare:dividend",
        source_fetched_at=dt.datetime(2026, 11, 24, tzinfo=dt.timezone.utc),
        frame=pd.DataFrame(rows),
    )


def _audit(root):
    return audit_dividend_tax_inputs(
        root, announcement_start=dt.date(2023, 6, 1),
        announcement_end=dt.date(2023, 7, 17),
        ex_start=dt.date(2023, 7, 17), ex_end=dt.date(2023, 7, 17),
    )


def test_latest_source_row_keeps_nan_cash_and_flags_bonus_face(tmp_path):
    _publish(tmp_path, dt.date(2023, 6, 1), _row("20230601", cash_div=0.1, cash_div_tax=0.1))
    _publish(tmp_path, dt.date(2023, 7, 11), _row("20230711"))
    report = _audit(tmp_path)
    assert report["implemented_source_rows"] == 2
    assert report["ex_date_key_count"] == 1
    assert report["counts"] == {
        "cash_both_missing_keys": 1,
        "positive_bonus_needs_face_review_keys": 1,
        "source_fetched_after_ex_date_keys": 1,
        "stock_components_agree_keys": 1,
    }
    event = report["events"][0]
    assert event["announcement_date"] == "2023-07-11"
    assert event["gross_cash_per_share"] is None
    assert event["after_tax_cash_per_share"] is None
    assert event["bonus_face_status"] == "issuer_review_required"
    assert report["source_partition_coverage"] == "unknown_without_empty_response_evidence"
    assert report["issuer_income_approval"] == "not_provided"
    assert len(report["partitions"]) == 2


def test_same_latest_announcement_has_no_arbitrary_winner(tmp_path):
    _publish(tmp_path, dt.date(2023, 7, 11),
             _row("20230711", cash_div=0.1, cash_div_tax=0.1),
             _row("20230711", cash_div=0.2, cash_div_tax=0.2))
    report = _audit(tmp_path)
    assert report["counts"] == {
        "ambiguous_latest_keys": 1, "source_fetched_after_ex_date_keys": 1,
    }
    assert report["events"][0]["status"] == "ambiguous_latest"
    assert len(report["events"][0]["record_ids"]) == 2


def test_distinct_fiscal_plans_on_one_ex_date_keep_both_source_rows(tmp_path):
    _publish(tmp_path, dt.date(2023, 3, 25),
             _row("20230325", ts_code="600188.SH", end_date="20230325",
                  imp_ann_date="20230710", cash_div=1.23, cash_div_tax=1.23,
                  stk_div=0.0, stk_bo_rate=0.0))
    _publish(tmp_path, dt.date(2023, 7, 1),
             _row("20230701", ts_code="600188.SH", end_date="20221231",
                  imp_ann_date="20230710", cash_div=3.07, cash_div_tax=3.07,
                  stk_div=0.5, stk_bo_rate=0.5))
    report = audit_dividend_tax_inputs(
        tmp_path, announcement_start=dt.date(2023, 3, 1),
        announcement_end=dt.date(2023, 7, 17),
        ex_start=dt.date(2023, 7, 17), ex_end=dt.date(2023, 7, 17),
    )
    assert report["record_version"] == 3
    assert report["counts"]["distinct_fiscal_plan_keys"] == 1
    event = report["events"][0]
    assert event["status"] == "distinct_fiscal_plans"
    assert [row["gross_cash_per_share"] for row in event["source_plans"]] == [1.23, 3.07]
    assert len({row["record_id"] for row in event["source_plans"]}) == 2


def test_gross_and_net_presence_are_independent(tmp_path):
    _publish(tmp_path, dt.date(2023, 7, 11),
             _row("20230711", ts_code="600000.SH", cash_div=0.1, cash_div_tax=None,
                  stk_div=0, stk_bo_rate=None, stk_co_rate=None),
             _row("20230711", ts_code="600001.SH", cash_div=None, cash_div_tax=0.1,
                  stk_div=0, stk_bo_rate=None, stk_co_rate=None))
    report = _audit(tmp_path)
    assert report["counts"] == {
        "cash_gross_missing_keys": 1, "cash_net_missing_keys": 1,
        "source_fetched_after_ex_date_keys": 2,
        "stock_none_keys": 2,
    }


def test_bonus_face_review_survives_missing_capitalization_component(tmp_path):
    _publish(tmp_path, dt.date(2023, 7, 11),
             _row("20230711", stk_co_rate=None))
    report = _audit(tmp_path)
    assert report["counts"]["stock_null_component_total_explained_keys"] == 1
    assert report["counts"]["positive_bonus_needs_face_review_keys"] == 1
    assert report["events"][0]["bonus_face_status"] == "issuer_review_required"


def test_null_stock_component_with_unexplained_total_stays_unresolved(tmp_path):
    _publish(tmp_path, dt.date(2023, 7, 11),
             _row("20230711", stk_div=0.3, stk_co_rate=None))
    report = _audit(tmp_path)
    assert report["counts"]["stock_component_unexplained_keys"] == 1
    assert report["counts"]["positive_bonus_needs_face_review_keys"] == 1


def test_tampered_owned_source_is_rejected(tmp_path):
    _publish(tmp_path, dt.date(2023, 7, 11), _row("20230711"))
    path = tmp_path / "dividend_events" / "2023-07-11" / "events.csv"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ContractError, match="tampered dividend events bytes"):
        _audit(tmp_path)


def test_invalid_bounds_and_empty_source_are_rejected(tmp_path):
    with pytest.raises(ContractError, match="no announcement partitions"):
        _audit(tmp_path)
    with pytest.raises(ContractError, match="invalid date bounds"):
        audit_dividend_tax_inputs(
            tmp_path, announcement_start=dt.date(2023, 7, 18),
            announcement_end=dt.date(2023, 7, 17),
            ex_start=dt.date(2023, 7, 17), ex_end=dt.date(2023, 7, 17),
        )


def _snapshot(root, day: str, *, rows=None):
    columns = list(_row(day))
    frame = pd.DataFrame(rows if rows is not None else [], columns=columns)
    return TushareDependencyStore(root).publish(
        "dividend", query={"ann_date": day, "fields": ",".join(columns)},
        source_fetched_at=dt.datetime(2026, 11, 25, tzinfo=dt.timezone.utc),
        frame=frame,
    )


def _audit_with_snapshots(dividend_root, source_root):
    return audit_dividend_tax_inputs(
        dividend_root, announcement_start=dt.date(2023, 7, 11),
        announcement_end=dt.date(2023, 7, 13),
        ex_start=dt.date(2023, 7, 17), ex_end=dt.date(2023, 7, 17),
        source_snapshot_root=source_root,
    )


def test_empty_source_responses_complete_retrospective_calendar_day_coverage(tmp_path):
    dividend_root, source_root = tmp_path / "events", tmp_path / "raw"
    _publish(dividend_root, dt.date(2023, 7, 11), _row("20230711"))
    _snapshot(source_root, "20230712")
    _snapshot(source_root, "20230713")
    report = _audit_with_snapshots(dividend_root, source_root)
    assert report["record_version"] == 3
    assert report["source_partition_coverage"] == "complete_retrospective_announcement_day_responses"
    assert report["empty_source_response_count"] == 2
    assert report["missing_announcement_days"] == []
    assert report["issuer_income_approval"] == "not_provided"
    assert len(report["raw_source_responses"]) == 2


def test_new_nonempty_source_response_requires_event_materialization(tmp_path):
    dividend_root, source_root = tmp_path / "events", tmp_path / "raw"
    _publish(dividend_root, dt.date(2023, 7, 11), _row("20230711"))
    _snapshot(source_root, "20230712", rows=[_row("20230712")])
    report = _audit_with_snapshots(dividend_root, source_root)
    assert report["source_partition_coverage"] == "incomplete_retrospective_announcement_day_responses"
    assert report["nonempty_unmaterialized_days"] == ["2023-07-12"]
    assert report["missing_announcement_days"] == ["2023-07-13"]


def test_source_response_conflict_and_tampered_bytes_fail_closed(tmp_path):
    dividend_root, source_root = tmp_path / "events", tmp_path / "raw"
    _publish(dividend_root, dt.date(2023, 7, 11), _row("20230711"))
    manifest = _snapshot(source_root, "20230711")
    report = _audit_with_snapshots(dividend_root, source_root)
    assert report["conflicting_announcement_days"] == ["2023-07-11"]
    artifact = (source_root / "tushare_dependencies" / "dividend"
                / f"generation={manifest['generation_id']}" / "data.parquet")
    artifact.write_bytes(artifact.read_bytes() + b"bad")
    with pytest.raises(ContractError, match="checksum mismatch"):
        _audit_with_snapshots(dividend_root, source_root)
