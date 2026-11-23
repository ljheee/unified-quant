from __future__ import annotations

import importlib.util
import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from uq.backtest.execution_facts import ExecutionFactsStore
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.contracts.artifacts import QualityReportStore
from uq.contracts.canonical_v2 import CanonicalV2Store, file_sha256_bytes
from uq.contracts.schema import load_schema
from uq.errors import ContractError
from uq.store.pit_store import CanonicalStore
from tests.test_publish_factor_partitions import V2_SCHEMA, bars


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/audit_execution_reference.py"
SPEC = importlib.util.spec_from_file_location("audit_execution_reference", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
DAYS = ("2025-01-06", "2025-01-07")
FIELDS = "ts_code,trade_date,pre_close,up_limit,down_limit"


def _facts() -> pd.DataFrame:
    return pd.DataFrame([{
        "date": day,
        "instrument": "600000.XSHG",
        "visible_at": f"{day}T09:00:00+08:00",
        "board": "main",
        "is_st": False,
        "suspended": False,
        "has_price_limit": True,
        "limit_up": upper,
        "limit_down": lower,
        "limit_reference_price": previous,
        "raw_previous_close": previous,
        "buy_lot": 100,
        "min_buy_shares": 100,
        "sell_lot": 100,
        "industry": None,
    } for day, previous, upper, lower in (
        (DAYS[0], 10.0, 11.0, 9.0),
        (DAYS[1], 11.0, 12.1, 9.9),
    )])


def _setup(tmp_path: Path, *, second: bool = True, duplicate: bool = False,
           placeholder_band: bool = False, unmatched_placeholder: bool = False):
    facts_root = tmp_path / "facts"
    source_root = tmp_path / "source"
    fact = ExecutionFactsStore(facts_root).publish(
        _facts(), source_id="fixture", source_approval_ref="fixture-only"
    )
    store = TushareDependencyStore(source_root)
    results = []
    for day, previous, upper, lower in (
        (DAYS[0], 10.0, 11.0, 9.0),
        (DAYS[1], 10.5, 12.1, 9.9),
    ):
        if day == DAYS[1] and not second:
            break
        source = pd.DataFrame({
            "ts_code": ["600000.SH"],
            "trade_date": [day.replace("-", "")],
            "pre_close": [previous],
            "up_limit": [99999.99 if placeholder_band and day == DAYS[0] else upper],
            "down_limit": [0.0 if placeholder_band and day == DAYS[0] else lower],
        })
        if unmatched_placeholder and day == DAYS[0]:
            source = pd.concat([source, pd.DataFrame({
                "ts_code": ["920931.BJ"], "trade_date": [day.replace("-", "")],
                "pre_close": [6.2], "up_limit": [99999.99], "down_limit": [0.0],
            })], ignore_index=True)
        if duplicate:
            source = pd.concat([source, source], ignore_index=True)
        query = {"trade_date": day.replace("-", ""), "fields": FIELDS}
        manifest = store.publish(
            "stk_limit", query=query,
            source_fetched_at=datetime(2026, 11, 13, tzinfo=timezone.utc),
            frame=source,
        )
        results.append({"status": "published", "query": query,
                        "generation_id": manifest["generation_id"]})
    report = tmp_path / "fetch.json"
    report.write_text(json.dumps({
        "endpoint": "stk_limit", "status": "published", "results": results,
    }), encoding="utf-8")
    return facts_root, fact["generation_id"], source_root, report


def test_audit_binds_source_snapshots_and_reports_value_differences(tmp_path, capsys):
    facts_root, generation, source_root, report = _setup(tmp_path)
    output = tmp_path / "audit.json"
    assert MODULE.main([
        "--facts-root", str(facts_root), "--facts-generation", generation,
        "--snapshot-root", str(source_root), "--fetch-report", str(report),
        "--out", str(output),
    ]) == 0
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["status"] == "source_coverage_complete"
    assert result["historical_vintage_verified"] is False
    assert result["totals"]["raw_previous_close_discrepancies"] == 1
    assert result["totals"]["limit_reference_discrepancies"] == 1
    assert result["totals"]["active_reference_discrepancies"] == 1
    assert result["totals"]["suspended_reference_discrepancies"] == 0
    assert result["totals"]["price_band_discrepancies"] == 0
    assert len(result["source_bindings"]) == 2
    capsys.readouterr()


def test_audit_marks_missing_source_session_without_claiming_complete(tmp_path):
    facts_root, generation, source_root, report = _setup(tmp_path, second=False)
    result = MODULE.audit(facts_root, generation, source_root, report)
    assert result["status"] == "missing_source_sessions"
    assert result["missing_source_sessions"] == [DAYS[1]]


def test_audit_rejects_duplicate_source_codes(tmp_path):
    facts_root, generation, source_root, report = _setup(tmp_path, duplicate=True)
    with pytest.raises(ContractError, match="duplicate instruments"):
        MODULE.audit(facts_root, generation, source_root, report)


def test_audit_reports_vendor_placeholder_without_comparing_it_as_a_price_band(tmp_path):
    facts_root, generation, source_root, report = _setup(tmp_path, placeholder_band=True)
    result = MODULE.audit(facts_root, generation, source_root, report)
    assert result["status"] == "source_coverage_complete"
    assert result["totals"]["source_zero_price_bands"] == 1
    assert result["totals"]["source_99999_99_0_placeholders"] == 1
    assert result["totals"]["matched_zero_price_bands"] == 1
    assert result["totals"]["comparable_price_bands"] == 1
    assert result["totals"]["price_band_discrepancies"] == 0
    assert result["totals"]["facts_limited_without_source_bands"] == 1


def test_audit_counts_unmatched_vendor_placeholder_without_treating_it_as_fact(tmp_path):
    facts_root, generation, source_root, report = _setup(
        tmp_path, unmatched_placeholder=True)
    result = MODULE.audit(facts_root, generation, source_root, report)
    assert result["totals"]["source_zero_price_bands"] == 1
    assert result["totals"]["source_99999_99_0_placeholders"] == 1
    assert result["totals"]["matched_zero_price_bands"] == 0
    assert result["totals"]["comparable_price_bands"] == 2


def test_reference_discrepancy_on_suspended_fact_is_reported_separately():
    fact = _facts().iloc[[0]].copy()
    fact.loc[fact.index[0], "suspended"] = True
    fact.loc[fact.index[0], "has_price_limit"] = False
    source = pd.DataFrame({
        "ts_code": ["600000.SH"], "trade_date": ["20250106"],
        "pre_close": [9.5], "up_limit": [10.45], "down_limit": [8.55],
    })
    totals = MODULE._compare_day(DAYS[0], fact, source)
    assert totals["active_reference_discrepancies"] == 0
    assert totals["suspended_reference_discrepancies"] == 1
    assert totals["facts_unlimited_with_source_bands"] == 1


def test_raw_daily_crosscheck_classifies_active_and_suspended_reference_differences():
    facts = pd.concat([_facts().iloc[[0]].copy(), _facts().iloc[[0]].copy()], ignore_index=True)
    facts.loc[1, "instrument"] = "600001.XSHG"
    facts.loc[1, "suspended"] = True
    facts.loc[1, "has_price_limit"] = False
    source = pd.DataFrame({
        "ts_code": ["600000.SH", "600001.SH"],
        "trade_date": ["20250106", "20250106"],
        "pre_close": [9.9, 9.8],
        "up_limit": [10.89, 10.78],
        "down_limit": [8.91, 8.82],
    })
    raw = MODULE._raw_daily_frame(
        DAYS[0], b"ts_code,trade_date,pre_close\n600000.SH,20250106,9.9\n"
    )
    result = MODULE._crosscheck_daily(DAYS[0], facts, source, raw)
    assert result["active_reference_differences"] == 1
    assert result["active_difference_daily_matches_source"] == 1
    assert result["active_difference_daily_matches_fact"] == 0
    assert result["suspended_reference_differences"] == 1
    assert result["suspended_difference_daily_missing"] == 1
    assert result["daily_source_preclose_differences"] == 0


def test_raw_daily_crosscheck_rejects_wrong_session_and_duplicate_codes():
    with pytest.raises(ContractError, match="another session"):
        MODULE._raw_daily_frame(
            DAYS[0], b"ts_code,trade_date,pre_close\n600000.SH,20250107,9.9\n"
        )
    with pytest.raises(ContractError, match="duplicate instruments"):
        MODULE._raw_daily_frame(
            DAYS[0], b"ts_code,trade_date,pre_close\n600000.SH,20250106,9.9\n"
            b"600000.SH,20250106,9.9\n"
        )


@pytest.mark.parametrize("manifest_version", [1, 2])
def test_bound_raw_daily_reads_both_canonical_manifest_versions_and_rejects_tamper(
    tmp_path, manifest_version,
):
    day = date(2025, 1, 6)
    raw = b"ts_code,trade_date,pre_close\n600000.SH,20250106,9.9\n"
    artifact = tmp_path / "raw" / day.isoformat() / "tushare-abc.bin"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(raw)
    binding = {"tushare": {
        "artifact_ref": f"raw/{day.isoformat()}/tushare-abc.bin",
        "checksum_sha256": hashlib.sha256(raw).hexdigest(),
    }}
    store = CanonicalStore(tmp_path) if manifest_version == 1 else CanonicalV2Store(tmp_path)
    if manifest_version == 1:
        store.publish(load_schema(V2_SCHEMA), day, bars(day), {}, {}, raw_artifacts=binding)
    else:
        schema = load_schema(V2_SCHEMA)
        generation = store.prepare_generation(schema, day, bars(day), {}, {},
                                              raw_artifacts=binding)
        report = QualityReportStore().save(tmp_path, {
            "report_version": 1, "binding_type": "canonical_v2",
            "bound_generation_id": generation, "policy": "reject_all", "status": "passed",
            "checks": [{"name": "coverage", "threshold": 0, "observed": 0,
                        "level": "error", "result": "passed"}],
            "errors": [], "warnings": [],
        })
        store.publish(load_schema(V2_SCHEMA), day, bars(day), {}, {},
                      quality_checksum=file_sha256_bytes((report / "report.json").read_bytes()),
                      raw_artifacts=binding)
    frame, verified = MODULE._bound_raw_daily(day.isoformat(), tmp_path)
    assert len(frame) == 1
    assert frame.iloc[0]["daily_pre_close"] == 9.9
    assert verified["checksum_sha256"] == binding["tushare"]["checksum_sha256"]
    assert len(verified["canonical_manifest_generation_id"]) == 64
    artifact.write_bytes(raw.replace(b"9.9", b"9.8"))
    with pytest.raises(ContractError, match="failed checksum"):
        MODULE._bound_raw_daily(day.isoformat(), tmp_path)
