"""Announcement timing, restatements and immutable financial candidates."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from tests.test_tushare_factor_candidates import _calendar_partition
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError
from uq.models.tushare_financial_candidates import (
    FinancialFactorCandidateStore,
    build_financial_factor_candidates,
)


DATES = [date(2025, 4, 30), date(2025, 5, 2), date(2025, 6, 2)]
NAME = "000001.SZ"
ROOT = Path(__file__).resolve().parents[1]


def _source_rows(dataset: str) -> pd.DataFrame:
    rows = []
    for period, announced, actual, values in (
        ("20231231", "20240430", "20240430",
         {"total_revenue": 1000., "n_income_attr_p": 40., "n_cashflow_act": 32.,
          "total_assets": 900., "total_liab": 360.}),
        ("20241231", "20250430", "20250501",
         {"total_revenue": 1200., "n_income_attr_p": 50., "n_cashflow_act": 60.,
          "total_assets": 1000., "total_liab": 400.}),
        ("20241231", "20250601", "20250601",
         {"total_revenue": 1300., "n_income_attr_p": 65., "n_cashflow_act": 65.,
          "total_assets": 1100., "total_liab": 440.}),
    ):
        row = {"ts_code": NAME, "ann_date": announced, "f_ann_date": actual,
               "end_date": period, "report_type": 1, "comp_type": 1}
        fields = {
            "income": ("total_revenue", "n_income_attr_p"),
            "cashflow": ("n_cashflow_act",),
            "balancesheet": ("total_assets", "total_liab"),
        }[dataset]
        row.update({field: values[field] for field in fields})
        rows.append(row)
    return pd.DataFrame(rows)


def _sources(tmp_path):
    store = TushareDependencyStore(tmp_path / "raw")
    ids = {}
    for dataset in ("income", "cashflow", "balancesheet"):
        manifest = store.publish(
            dataset, query={"ts_code": NAME},
            source_fetched_at=datetime(2026, 11, 14, tzinfo=timezone.utc),
            frame=_source_rows(dataset),
        )
        ids[dataset] = [manifest["generation_id"]]
    bars = tmp_path / "bars"
    for day in DATES:
        _calendar_partition(bars, day)
    return ids, bars


def _build(tmp_path, ids, bars):
    return build_financial_factor_candidates(
        source_root=tmp_path / "raw", bars_root=bars,
        snapshot_generations=ids, decision_sessions=DATES,
    )


def test_financial_candidate_uses_visible_common_period_and_revisions(tmp_path):
    ids, bars = _sources(tmp_path)
    bundle = _build(tmp_path, ids, bars)
    rows = bundle.factors.set_index("decision_date")
    assert rows.loc["2025-04-30", "report_period"] == "2023-12-31"
    assert pd.isna(rows.loc["2025-04-30", "revenue_growth_yoy"])
    assert rows.loc["2025-05-02", "report_period"] == "2024-12-31"
    assert rows.loc["2025-05-02", "statement_announced_on"] == "2025-05-01"
    assert rows.loc["2025-05-02", "profit_cash_conversion"] == pytest.approx(1.2)
    assert rows.loc["2025-05-02", "revenue_growth_yoy"] == pytest.approx(.2)
    assert rows.loc["2025-05-02", "debt_to_assets"] == pytest.approx(.4)
    assert rows.loc["2025-06-02", "revenue_growth_yoy"] == pytest.approx(.3)
    assert rows.loc["2025-06-02", "profit_cash_conversion"] == pytest.approx(1.)
    assert bundle.manifest["strict_pit_eligible"] is False
    assert bundle.manifest["historical_vintage_verified"] is False
    assert bundle.manifest["source_coverage_verified"] is False

    store = FinancialFactorCandidateStore(tmp_path / "candidate")
    published = store.publish(bundle)
    assert store.publish(bundle) == published
    readback = store.read(published["generation_id"], source_root=tmp_path / "raw", bars_root=bars)
    pd.testing.assert_frame_equal(readback["factors"], bundle.factors)
    assert readback["manifest"] == published


def test_financial_candidate_refuses_partial_or_ambiguous_source(tmp_path):
    ids, bars = _sources(tmp_path)
    bad = dict(ids)
    bad.pop("cashflow")
    with pytest.raises(ContractError, match="require income, cashflow and balancesheet"):
        _build(tmp_path, bad, bars)

    source = TushareDependencyStore(tmp_path / "raw")
    duplicate = _source_rows("income")
    duplicate.loc[len(duplicate)] = duplicate.iloc[1].to_dict()
    duplicate.loc[len(duplicate) - 1, "total_revenue"] = 9999.
    extra = source.publish(
        "income", query={"ts_code": NAME, "start_date": "20240101"},
        source_fetched_at=datetime(2026, 11, 14, tzinfo=timezone.utc), frame=duplicate,
    )
    bad = {**ids, "income": [extra["generation_id"]]}
    with pytest.raises(ContractError, match="conflicting financial revisions"):
        _build(tmp_path, bad, bars)


def test_financial_candidate_rejects_wrong_security_and_tampered_artifact(tmp_path):
    ids, bars = _sources(tmp_path)
    source = TushareDependencyStore(tmp_path / "raw")
    wrong = _source_rows("cashflow")
    wrong.loc[0, "ts_code"] = "600000.SH"
    extra = source.publish(
        "cashflow", query={"ts_code": NAME, "start_date": "20240101"},
        source_fetched_at=datetime(2026, 11, 14, tzinfo=timezone.utc), frame=wrong,
    )
    with pytest.raises(ContractError, match="another instrument"):
        _build(tmp_path, {**ids, "cashflow": [extra["generation_id"]]}, bars)

    bundle = _build(tmp_path, ids, bars)
    store = FinancialFactorCandidateStore(tmp_path / "candidate")
    manifest = store.publish(bundle)
    artifact = tmp_path / "candidate" / "tushare_financial_factor_candidates" / (
        "generation=" + manifest["generation_id"]
    ) / "factors.parquet"
    with artifact.open("ab") as stream:
        stream.write(b"tamper")
    with pytest.raises(ContractError, match="checksum"):
        store.read(manifest["generation_id"])


def test_financial_candidate_cli_publishes_and_reads(tmp_path):
    ids, bars = _sources(tmp_path)
    source_ids = tmp_path / "source-ids.json"
    source_ids.write_text(json.dumps(ids), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/build_tushare_financial_candidates.py"),
         "--source-root", str(tmp_path / "raw"), "--bars-root", str(bars),
         "--candidate-root", str(tmp_path / "output"),
         "--snapshot-generations-json", str(source_ids),
         "--start-date", DATES[0].isoformat(), "--end-date", DATES[-1].isoformat()],
        capture_output=True, text=True, check=True,
    )
    summary = json.loads(result.stdout)
    assert summary["status"] == "diagnostic_published"
    assert summary["row_count"] == len(DATES)
    assert summary["strict_pit_eligible"] is False


def test_financial_company_type_is_explicitly_unavailable(tmp_path):
    ids, bars = _sources(tmp_path)
    source = TushareDependencyStore(tmp_path / "raw")
    bank_ids = {}
    for dataset in ("income", "cashflow", "balancesheet"):
        frame = _source_rows(dataset)
        frame["comp_type"] = 2
        published = source.publish(
            dataset, query={"ts_code": NAME, "report_type": "bank-test"},
            source_fetched_at=datetime(2026, 11, 14, tzinfo=timezone.utc), frame=frame,
        )
        bank_ids[dataset] = [published["generation_id"]]
    result = _build(tmp_path, bank_ids, bars)
    assert result.factors["source_status"].tolist() == ["unsupported_company_type"] * len(DATES)
    assert result.factors["profit_cash_conversion"].isna().all()


def test_financial_candidate_rejects_ratio_overflow(tmp_path):
    ids, bars = _sources(tmp_path)
    source = TushareDependencyStore(tmp_path / "raw")
    changes = {"income": ("n_income_attr_p", 1e-308),
               "cashflow": ("n_cashflow_act", 1e308)}
    for dataset, (field, value) in changes.items():
        frame = _source_rows(dataset)
        frame.loc[1, field] = value
        published = source.publish(
            dataset, query={"ts_code": NAME, "variant": "ratio-overflow"},
            source_fetched_at=datetime(2026, 11, 14, tzinfo=timezone.utc), frame=frame,
        )
        ids[dataset] = [published["generation_id"]]
    with pytest.raises(ContractError, match="profit cash conversion is not finite"):
        _build(tmp_path, ids, bars)
