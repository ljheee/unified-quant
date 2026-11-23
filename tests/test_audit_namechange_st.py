from __future__ import annotations

import importlib.util
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from uq.backtest.execution_facts import ExecutionFactsStore
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/audit_namechange_st.py"
SPEC = importlib.util.spec_from_file_location("audit_namechange_st", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
FIELDS = "ts_code,name,start_date,end_date,ann_date,change_reason"


def _facts() -> pd.DataFrame:
    return pd.DataFrame([{
        "date": day, "instrument": instrument,
        "visible_at": f"{day}T09:00:00+08:00",
        "board": "main", "is_st": False, "suspended": False,
        "has_price_limit": True, "limit_up": 11.0, "limit_down": 9.0,
        "limit_reference_price": 10.0, "raw_previous_close": 10.0,
        "buy_lot": 100, "min_buy_shares": 100, "sell_lot": 100,
        "industry": None,
    } for day in ("2025-01-06", "2025-01-07")
        for instrument in ("600001.XSHG", "600002.XSHG", "600003.XSHG")])


def _setup(tmp_path: Path, *, bad_announcement: bool = False,
           unmappable_code: bool = False):
    facts_root = tmp_path / "facts"
    facts = ExecutionFactsStore(facts_root).publish(
        _facts(), source_id="fixture", source_approval_ref="diagnostic fixture"
    )
    source_root = tmp_path / "source"
    query = {"start_date": "20250101", "end_date": "20250131", "fields": FIELDS}
    frame = pd.DataFrame({
        "ts_code": ["600001.SH", "600003.SH"],
        "name": ["*ST甲", "ST丙"],
        "start_date": ["20250106", "20250106"],
        "end_date": [None, None],
        "ann_date": ["20241231" if bad_announcement else "20250103", "20250106"],
        "change_reason": ["ST", "ST"],
    })
    if unmappable_code:
        frame = pd.concat([frame, pd.DataFrame({
            "ts_code": ["X19363.SH"], "name": ["万联证券"],
            "start_date": ["20190821"], "end_date": [None],
            "ann_date": ["20250103"], "change_reason": ["其他"],
        })], ignore_index=True)
    snapshot = TushareDependencyStore(source_root).publish(
        "namechange", query=query,
        source_fetched_at=datetime(2026, 11, 13, tzinfo=timezone.utc), frame=frame,
    )
    fetch_report = tmp_path / "fetch.json"
    fetch_report.write_text(json.dumps({
        "endpoint": "namechange", "status": "published",
        "query_count": 1, "row_count": len(frame),
        "results": [{"status": "published", "query": query, "row_count": len(frame),
                     "generation_id": snapshot["generation_id"]}],
    }), encoding="utf-8")
    return facts_root, facts["generation_id"], source_root, fetch_report


def test_audit_namechange_reports_prior_day_st_candidates_and_unknowns(tmp_path, capsys):
    facts_root, generation, source_root, fetch_report = _setup(tmp_path)
    output = tmp_path / "audit.json"
    assert MODULE.main([
        "--facts-root", str(facts_root), "--facts-generation", generation,
        "--snapshot-root", str(source_root), "--fetch-report", str(fetch_report),
        "--announcement-start", "2025-01-01", "--announcement-end", "2025-01-31",
        "--out", str(output),
    ]) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["status"] == "diagnostic_only"
    assert report["historical_vintage_verified"] is False
    assert report["source_rows"] == 2
    assert report["source_unmappable_code_rows"] == 0
    assert len(report["source_bindings"]) == 1
    assert report["totals"]["fact_rows"] == 6
    assert report["totals"]["name_history_covered_fact_rows"] == 4
    assert report["totals"]["name_history_missing_fact_rows"] == 2
    assert report["totals"]["candidate_st_prior_announcement_rows"] == 3
    assert report["totals"]["candidate_st_same_day_announcement_rows"] == 1
    assert report["totals"]["candidate_st_disagrees_with_fact_rows"] == 3
    capsys.readouterr()


def test_audit_namechange_rejects_source_announcement_outside_bound_query(tmp_path):
    facts_root, generation, source_root, fetch_report = _setup(tmp_path, bad_announcement=True)
    with pytest.raises(ContractError, match="outside its bound query"):
        MODULE.audit(
            facts_root, generation, source_root, fetch_report,
            announcement_start=date(2025, 1, 1), announcement_end=date(2025, 1, 31),
        )


def test_audit_namechange_requires_every_annual_query(tmp_path):
    facts_root, generation, source_root, fetch_report = _setup(tmp_path)
    with pytest.raises(ContractError, match="completed annual fetch report"):
        MODULE.audit(
            facts_root, generation, source_root, fetch_report,
            announcement_start=date(2024, 12, 1), announcement_end=date(2025, 1, 31),
        )


def test_audit_namechange_reports_unmappable_source_code_without_losing_other_rows(tmp_path):
    facts_root, generation, source_root, fetch_report = _setup(tmp_path, unmappable_code=True)
    report = MODULE.audit(
        facts_root, generation, source_root, fetch_report,
        announcement_start=date(2025, 1, 1), announcement_end=date(2025, 1, 31),
    )
    assert report["source_rows"] == 3
    assert report["source_unmappable_code_rows"] == 1
    assert report["totals"]["candidate_st_prior_announcement_rows"] == 3
