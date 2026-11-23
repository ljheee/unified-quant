"""First-observation prior closes use only earlier raw bars and retain uncertainty."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pandas as pd
import pytest

from scripts.audit_first_observation_prior_close import _source_references, publish_archive, read_archive
from scripts.audit_first_observation_gap import audit as audit_missing_tdx
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError
from uq.evaluation.first_observation import (
    audit_tdx_prior_closes, first_observation_targets, reconcile_cash_exdate_differences,
)


def test_first_observation_audit_uses_last_prior_bar_and_marks_absence():
    facts = pd.DataFrame([
        {"date": "2025-01-02", "instrument": "600000.XSHG", "raw_previous_close": 10.},
        {"date": "2025-01-03", "instrument": "600000.XSHG", "raw_previous_close": 10.},
        {"date": "2025-01-03", "instrument": "000525.XSHE", "raw_previous_close": 5.51},
        {"date": "2025-01-03", "instrument": "301999.XSHE", "raw_previous_close": 10.},
    ])
    targets = first_observation_targets(facts, window_start="2025-01-02")
    assert [(row["date"], row["instrument"]) for row in targets] == [
        ("2025-01-03", "000525.XSHE"), ("2025-01-03", "301999.XSHE"),
    ]
    bars = pd.DataFrame([
        {"session_date": "2025-01-01", "instrument": "000525.XSHE", "close": 5.48},
        {"session_date": "2025-01-02", "instrument": "000525.XSHE", "close": 5.5300002},
        {"session_date": "2025-01-03", "instrument": "000525.XSHE", "close": 5.51},
        {"session_date": "2025-01-03", "instrument": "301999.XSHE", "close": 10.},
    ])
    result = audit_tdx_prior_closes(targets, bars, source_preclose={
        ("2025-01-03", "000525.XSHE"): 5.53,
        ("2025-01-03", "301999.XSHE"): 10.,
    })
    assert result["summary"] == {
        "target_count": 2, "tdx_prior_found": 1, "tdx_prior_missing": 1,
        "tdx_tushare_reference_matches": 1, "tdx_tushare_reference_differs": 0,
        "tushare_reference_missing": 0,
    }
    assert result["rows"][0]["tdx_prior_session"] == "2025-01-02"
    assert result["rows"][1]["tdx_prior_session"] is None


def test_first_observation_audit_rejects_duplicate_or_unrequested_tdx_rows():
    target = [{"date": "2025-01-03", "instrument": "000525.XSHE",
               "fact_raw_previous_close_cny": 5.51}]
    prior = pd.DataFrame([
        {"session_date": "2025-01-02", "instrument": "000525.XSHE", "close": 5.53},
    ])
    reference = {("2025-01-03", "000525.XSHE"): 5.53}
    with pytest.raises(ContractError, match="duplicate TDX"):
        audit_tdx_prior_closes(target, pd.concat([prior, prior]), source_preclose=reference)
    with pytest.raises(ContractError, match="unrequested"):
        audit_tdx_prior_closes(target, prior.assign(instrument="600000.XSHG"),
                               source_preclose=reference)
    with pytest.raises(ContractError, match="reference keys"):
        audit_tdx_prior_closes(target, prior, source_preclose={})


def test_first_observation_archive_reads_back_and_rejects_changed_bars(tmp_path):
    target = [{"date": "2025-01-03", "instrument": "000525.XSHE",
               "fact_raw_previous_close_cny": 5.51}]
    bars = pd.DataFrame([
        {"session_date": pd.Timestamp("2025-01-02"), "instrument": "000525.XSHE", "close": 5.53},
    ])
    comparison = audit_tdx_prior_closes(target, bars, source_preclose={
        ("2025-01-03", "000525.XSHE"): 5.53,
    })
    digest = "a" * 64
    payload = {
        "record_version": 1, "kind": "tdx_first_observation_prior_close_audit",
        "scope": "retrospective_diagnostic_not_open_time_proof",
        "historical_vendor_vintage_verified": False,
        "source_bindings": {
            "execution_facts": {
                "generation_id": digest, "manifest_digest_sha256": digest,
                "data_checksum_sha256": digest, "logical_checksum_sha256": digest,
            },
            "stk_limit_fetch_report_sha256": digest,
            "stk_limit_snapshots": [{
                "date": "2025-01-03", "generation_id": digest, "data_checksum_sha256": digest,
            }],
        },
        "tdx_fetch": {
            "server": ["127.0.0.1", 7709], "status": "success",
            "requested_start": "2024-01-01", "requested_end": "2025-01-02",
            "fetched_at_utc": "2025-01-04T00:00:00+00:00",
            "requested_symbols": 1, "returned_symbols": 1, "errors": [], "warnings": [],
        },
        "rows": comparison["rows"], "summary": comparison["summary"],
        "environment_binding": {
            "git_head": "b" * 40, "code_fingerprint": digest,
            "environment_lock_digest_sha256": digest,
        },
    }
    manifest = publish_archive(tmp_path, payload, raw=b"TDX raw response\n", bars=bars)
    generation = manifest["generation_id"]
    assert read_archive(tmp_path, generation) == manifest
    assert publish_archive(tmp_path, payload, raw=b"TDX raw response\n", bars=bars) == manifest
    normalized = tmp_path / "tdx_first_observation_audit" / f"generation={generation}" / "normalized.parquet"
    normalized.write_bytes(normalized.read_bytes() + b"changed")
    with pytest.raises(ContractError, match="checksum mismatch"):
        read_archive(tmp_path, generation)


def test_first_observation_source_binding_requires_exact_snapshot_query(tmp_path):
    query = {
        "fields": "ts_code,trade_date,pre_close,up_limit,down_limit",
        "trade_date": "20250103",
    }
    snapshot = TushareDependencyStore(tmp_path / "source").publish(
        "stk_limit", query=query, source_fetched_at=datetime.now(timezone.utc),
        frame=pd.DataFrame([{
            "ts_code": "000525.SZ", "trade_date": "20250103", "pre_close": 5.53,
            "up_limit": 6.08, "down_limit": 4.98,
        }]),
    )
    item = {
        "query": query, "generation_id": snapshot["generation_id"],
        "data_checksum_sha256": snapshot["data_artifact"]["checksum_sha256"],
        "row_count": 1, "status": "published",
    }
    report = tmp_path / "fetch.json"
    report.write_text(json.dumps({
        "endpoint": "stk_limit", "status": "published", "query_count": 1,
        "results": [item],
    }), encoding="utf-8")
    target = [{"date": "2025-01-03", "instrument": "000525.XSHE",
               "fact_raw_previous_close_cny": 5.51}]
    source, bindings, digest = _source_references(target, tmp_path / "source", report)
    assert source == {("2025-01-03", "000525.XSHE"): 5.53}
    assert bindings == [{
        "date": "2025-01-03", "generation_id": snapshot["generation_id"],
        "data_checksum_sha256": snapshot["data_artifact"]["checksum_sha256"],
    }]
    assert len(digest) == 64
    item["query"] = {**query, "fields": "ts_code,trade_date,pre_close"}
    report.write_text(json.dumps({
        "endpoint": "stk_limit", "status": "published", "query_count": 1,
        "results": [item],
    }), encoding="utf-8")
    with pytest.raises(ContractError, match="unexpected query"):
        _source_references(target, tmp_path / "source", report)


def test_cash_exdate_reconciliation_requires_one_earlier_implemented_event():
    audit_rows = [{
        "date": "2026-01-12", "instrument": "603400.XSHG",
        "tdx_prior_close_cny": 55.0000001,
        "tushare_stk_limit_pre_close_cny": 54.5,
        "tdx_matches_tushare_reference": False,
    }]
    event = {
        "record_id": "event-1", "instrument": "603400.XSHG",
        "ann_date": "2025-11-18", "imp_ann_date": "2026-01-06",
        "ex_date": "2026-01-12", "div_proc": "实施",
        "cash_div_tax": 0.5, "stk_div": 0., "stk_bo_rate": None,
        "stk_co_rate": None,
    }
    result = reconcile_cash_exdate_differences(audit_rows, pd.DataFrame([event]))
    assert result[0]["status"] == "cash_ex_date_consistent"
    assert result[0]["cash_adjusted_candidate_cny"] == 54.5
    assert result[0]["record_id"] == "event-1"
    late = {**event, "record_id": "event-late", "imp_ann_date": "2026-01-12"}
    assert reconcile_cash_exdate_differences(
        audit_rows, pd.DataFrame([late])
    )[0]["status"] == "not_announced_before_session"
    assert reconcile_cash_exdate_differences(
        audit_rows, pd.DataFrame([event, {**event, "record_id": "event-2"}])
    )[0]["status"] == "ambiguous_events"


def test_missing_tdx_prior_uses_bound_raw_daily_before_target(tmp_path):
    target = [{"date": "2024-07-08", "instrument": "920680.XBSE",
               "fact_raw_previous_close_cny": 10.52}]
    bars = pd.DataFrame()
    comparison = audit_tdx_prior_closes(target, bars, source_preclose={
        ("2024-07-08", "920680.XBSE"): 11.22,
    })
    digest = "a" * 64
    payload = {
        "record_version": 1, "kind": "tdx_first_observation_prior_close_audit",
        "scope": "retrospective_diagnostic_not_open_time_proof",
        "historical_vendor_vintage_verified": False,
        "source_bindings": {
            "execution_facts": {key: digest for key in (
                "generation_id", "manifest_digest_sha256", "data_checksum_sha256",
                "logical_checksum_sha256")},
            "stk_limit_fetch_report_sha256": digest,
            "stk_limit_snapshots": [{
                "date": "2024-07-08", "generation_id": digest,
                "data_checksum_sha256": digest,
            }],
        },
        "tdx_fetch": {
            "server": ["127.0.0.1", 7709], "status": "empty",
            "requested_start": "2024-06-01", "requested_end": "2024-07-07",
            "fetched_at_utc": "2026-11-15T00:00:00+00:00",
            "requested_symbols": 1, "returned_symbols": 0, "errors": [], "warnings": [],
        },
        "rows": comparison["rows"], "summary": comparison["summary"],
        "environment_binding": {
            "git_head": "b" * 40, "code_fingerprint": digest,
            "environment_lock_digest_sha256": digest,
        },
    }
    archive = publish_archive(tmp_path / "archive", payload, raw=b"", bars=bars)
    query = {"ts_code": "920680.BJ", "start_date": "20240601",
             "end_date": "20240707", "fields": "ts_code,trade_date,close,pre_close"}
    frame = pd.DataFrame([{
        "ts_code": "920680.BJ", "trade_date": "20240705", "close": 11.22,
        "pre_close": 11.5,
    }])
    store = TushareDependencyStore(tmp_path / "source")
    snapshot = store.publish("daily", query=query,
                             source_fetched_at=datetime(2026, 11, 15, tzinfo=timezone.utc),
                             frame=frame)
    item = {"query": query, "status": "published", "row_count": 1,
            "generation_id": snapshot["generation_id"],
            "data_checksum_sha256": snapshot["data_artifact"]["checksum_sha256"]}
    report = tmp_path / "daily-fetch.json"
    report.write_text(json.dumps({"endpoint": "daily", "status": "published",
                                  "query_count": 1, "results": [item]}), encoding="utf-8")
    result = audit_missing_tdx(
        tmp_path / "archive", archive["generation_id"], tmp_path / "source",
        snapshot["generation_id"], report, target_date="2024-07-08",
        instrument="920680.XBSE",
    )
    assert result["last_prior_session"] == "2024-07-05"
    assert result["last_prior_raw_close_cny"] == 11.22
    assert result["raw_close_matches_reference"] is True
    assert result["historical_vendor_vintage_verified"] is False
    item["query"] = {**query, "end_date": "20240706"}
    report.write_text(json.dumps({"endpoint": "daily", "status": "published",
                                  "query_count": 1, "results": [item]}), encoding="utf-8")
    with pytest.raises(ContractError, match="query or fetch binding"):
        audit_missing_tdx(
            tmp_path / "archive", archive["generation_id"], tmp_path / "source",
            snapshot["generation_id"], report, target_date="2024-07-08",
            instrument="920680.XBSE",
        )
