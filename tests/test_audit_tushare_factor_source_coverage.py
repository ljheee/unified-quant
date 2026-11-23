"""The retrospective source audit must bind real snapshot bytes and calendar evidence."""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import importlib.util
import json
from pathlib import Path

import pandas as pd
import pytest

from uq.contracts.gate_contracts import sha256_json
from uq.contracts.index_membership import IndexMembershipStore
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/audit_tushare_factor_source_coverage.py"
_SPEC = importlib.util.spec_from_file_location("audit_tushare_factor_source_coverage", _SCRIPT)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


def _fixture(tmp_path: Path, *, top_empty: bool = False, offdate_basic: bool = False):
    store_root = tmp_path / "source"
    store = TushareDependencyStore(store_root)
    day = "20231229"
    frames = {
        "daily": pd.DataFrame({"ts_code": ["600000.SH", "830799.BJ"],
                               "trade_date": [day, day], "close": [10.0, 5.0],
                               "pre_close": [9.9, 4.9], "open": [10.0, 5.0],
                               "high": [10.1, 5.1], "low": [9.8, 4.8],
                               "vol": [100.0, 100.0], "amount": [1000.0, 500.0]}),
        "daily_basic": pd.DataFrame({
            "ts_code": ["600000.SH"], "trade_date": ["20231228" if offdate_basic else day],
            "pe_ttm": [10.0], "pb": [1.0], "ps_ttm": [2.0], "dv_ttm": [1.0],
            "turnover_rate_f": [3.0], "volume_ratio": [1.2], "total_mv": [100.0],
        }),
        "moneyflow": pd.DataFrame({
            "ts_code": ["600000.SH"], "trade_date": [day], "net_mf_amount": [1.0],
            "buy_lg_amount": [2.0], "buy_elg_amount": [1.0],
            "sell_lg_amount": [1.0], "sell_elg_amount": [0.5],
        }),
        "top_list": pd.DataFrame({
            "ts_code": [] if top_empty else ["600000.SH", "600000.SH", "110044.SH"],
            "trade_date": [] if top_empty else [day, day, day],
            "reason": [] if top_empty else ["涨幅", "换手", "债券异动"],
        }),
    }
    paths = {}
    for dataset, frame in frames.items():
        query = {"trade_date": day}
        if dataset == "daily":
            query["fields"] = "ts_code,trade_date,open,high,low,close,pre_close,vol,amount"
        manifest = store.publish(dataset, query=query,
                                 source_fetched_at=datetime.now(timezone.utc), frame=frame)
        report = {
            "kind": "tushare_dependency_fetch", "endpoint": dataset,
            "status": "published", "query_count": 1, "row_count": len(frame),
            "results": [{"status": "published", "query": query,
                         "generation_id": manifest["generation_id"],
                         "row_count": len(frame),
                         "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"]}],
        }
        path = tmp_path / f"{dataset}.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        paths[dataset] = path
    payload = tmp_path / "eastmoney.json"
    payload.write_text(json.dumps({"rc": 0, "data": {"klines": ["2023-12-29,1"]}}),
                       encoding="utf-8")
    calendar = {
        "kind": "trading_grade_daily_history_validation", "year": 2023,
        "source_summary_sha256": sha256(paths["daily"].read_bytes()).hexdigest(),
        "calendar_payload_path": str(payload),
        "calendar_payload_sha256": sha256(payload.read_bytes()).hexdigest(),
        "session_dates": ["2023-12-29"],
    }
    calendar["generation_id"] = sha256_json(calendar)
    calendar_path = tmp_path / "calendar-validation.json"
    calendar_path.write_text(json.dumps(calendar), encoding="utf-8")
    return store_root, paths, calendar_path, payload


def _kwargs(inputs):
    source_root, paths, calendar_path, _ = inputs
    return {
        "source_root": source_root, "year": 2023, "daily_report": paths["daily"],
        "daily_basic_report": paths["daily_basic"], "moneyflow_report": paths["moneyflow"],
        "top_list_report": paths["top_list"], "calendar_validation": calendar_path,
    }


@pytest.mark.parametrize("top_empty", [False, True])
def test_source_audit_reads_all_owning_snapshots_and_records_unusable_empty_list(tmp_path, top_empty):
    inputs = _fixture(tmp_path, top_empty=top_empty)
    output = tmp_path / "audit.json"
    args = ["--source-root", str(inputs[0]), "--year", "2023"]
    for dataset, option in (("daily", "--daily-report"),
                            ("daily_basic", "--daily-basic-report"),
                            ("moneyflow", "--moneyflow-report"),
                            ("top_list", "--top-list-report")):
        args.extend((option, str(inputs[1][dataset])))
    args.extend(("--calendar-validation", str(inputs[2]), "--out", str(output)))
    assert _MODULE.main(args) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report == _MODULE.build_report(**_kwargs(inputs))
    assert report["generation_id"] == sha256_json({
        key: value for key, value in report.items() if key != "generation_id"
    })
    assert report["dataset_summary"]["daily_basic"]["missing_by_suffix"] == {"BJ": 1}
    assert report["dataset_summary"]["moneyflow"]["missing_by_suffix"] == {"BJ": 1}
    assert report["candidate_top_list_usable"] is not top_empty
    assert report["dataset_summary"]["top_list"]["duplicate_code_days"] == int(not top_empty)
    assert _MODULE.main(args) == 2  # Immutable diagnostic output is not overwritten.


def test_source_audit_rejects_changed_calendar_payload_and_wrong_date_snapshot(tmp_path):
    inputs = _fixture(tmp_path)
    inputs[3].write_text(json.dumps({"rc": 0, "data": {"klines": ["2023-12-28,1"]}}),
                         encoding="utf-8")
    with pytest.raises(ContractError, match="calendar payload checksum"):
        _MODULE.build_report(**_kwargs(inputs))
    wrong = _fixture(tmp_path / "wrong", offdate_basic=True)
    with pytest.raises(ContractError, match="another session"):
        _MODULE.build_report(**_kwargs(wrong))


def test_source_audit_rejects_a_missing_fetch_session(tmp_path):
    inputs = _fixture(tmp_path)
    report_path = inputs[1]["moneyflow"]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["results"] = []
    report["query_count"] = 0
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ContractError, match="independent calendar"):
        _MODULE.build_report(**_kwargs(inputs))


def test_source_audit_rejects_scoped_query_claiming_whole_market(tmp_path):
    inputs = _fixture(tmp_path)
    report_path = inputs[1]["moneyflow"]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["results"][0]["query"]["ts_code"] = "600000.SH"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ContractError, match="whole-market"):
        _MODULE.build_report(**_kwargs(inputs))


def test_source_audit_binds_monthly_membership_and_preserves_missing_bar_keys(tmp_path):
    inputs = _fixture(tmp_path)
    membership_root = tmp_path / "membership"
    membership = IndexMembershipStore(membership_root)
    membership.publish(
        universe_id="csi-all", index_code="000985.CSI", source="tushare:index_weight:000985.CSI",
        source_fetched_at=datetime.now(timezone.utc),
        snapshot_date=datetime(2023, 12, 28).date(), publish_lag_days=0,
        trading_days=[datetime(2023, 12, 29).date(), datetime(2024, 1, 2).date()],
        members=pd.DataFrame({"instrument": [
            "600000.XSHG", "830799.XBSE", "000001.XSHE",
        ]}),
    )
    kwargs = {**_kwargs(inputs), "membership_root": membership_root, "universe_id": "csi-all"}
    report = _MODULE.build_report(**kwargs)
    assert report["record_version"] == 2
    assert report["membership_coverage"]["pit_precision"] == "monthly_approximation"
    assert report["membership_coverage"]["member_security_days"] == 3
    assert report["membership_coverage"]["without_daily_by_suffix"] == {"SZ": 1}
    assert report["daily_coverage"][0]["membership"]["without_daily"] == ["000001.SZ"]
    assert report["strict_pit_eligible"] is False

    suspension_query = {"trade_date": "20231229", "suspend_type": "S"}
    suspension_manifest = TushareDependencyStore(inputs[0]).publish(
        "suspend_d", query=suspension_query, source_fetched_at=datetime.now(timezone.utc),
        frame=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20231229"],
                            "suspend_type": ["S"]}),
    )
    suspension_report = tmp_path / "suspend_d.json"
    suspension_report.write_text(json.dumps({
        "kind": "tushare_dependency_fetch", "endpoint": "suspend_d", "status": "published",
        "query_count": 1, "row_count": 1,
        "results": [{"status": "published", "query": suspension_query,
                     "generation_id": suspension_manifest["generation_id"], "row_count": 1,
                     "data_checksum_sha256": suspension_manifest["data_artifact"]["checksum_sha256"]}],
    }), encoding="utf-8")
    reconciled = _MODULE.build_report(**kwargs, suspend_d_report=suspension_report)
    assert reconciled["record_version"] == 3
    assert reconciled["suspension_coverage"]["all_member_bar_gaps_match_same_day_suspension"]
    assert reconciled["suspension_coverage"]["member_bar_gap_matched_security_days"] == 1
    assert reconciled["daily_coverage"][0]["membership"]["not_in_same_day_suspension"] == []

    empty_suspension = TushareDependencyStore(inputs[0]).publish(
        "suspend_d", query=suspension_query, source_fetched_at=datetime.now(timezone.utc),
        frame=pd.DataFrame({"ts_code": [], "trade_date": [], "suspend_type": []}),
    )
    empty_report = tmp_path / "empty-suspend_d.json"
    empty_payload = json.loads(suspension_report.read_text(encoding="utf-8"))
    empty_payload["results"][0].update({
        "generation_id": empty_suspension["generation_id"], "row_count": 0,
        "data_checksum_sha256": empty_suspension["data_artifact"]["checksum_sha256"],
    })
    empty_payload["row_count"] = 0
    empty_report.write_text(json.dumps(empty_payload), encoding="utf-8")
    delisting_query = {"list_status": "D", "fields": "ts_code,list_status,list_date,delist_date"}
    delisting_manifest = TushareDependencyStore(inputs[0]).publish(
        "stock_basic", query=delisting_query, source_fetched_at=datetime.now(timezone.utc),
        frame=pd.DataFrame({"ts_code": ["000001.SZ"], "list_status": ["D"],
                            "list_date": ["19910403"], "delist_date": ["20231229"]}),
    )
    delistings_report = tmp_path / "delistings.json"
    delistings_report.write_text(json.dumps({
        "kind": "tushare_dependency_fetch", "endpoint": "stock_basic", "status": "published",
        "query_count": 1, "row_count": 1,
        "results": [{"status": "published", "query": delisting_query,
                     "generation_id": delisting_manifest["generation_id"], "row_count": 1,
                     "data_checksum_sha256": delisting_manifest["data_artifact"]["checksum_sha256"]}],
    }), encoding="utf-8")
    delisted = _MODULE.build_report(**kwargs, suspend_d_report=empty_report,
                                   delistings_report=delistings_report)
    assert delisted["record_version"] == 4
    assert delisted["suspension_coverage"]["member_bar_gap_unmatched_security_days"] == 1
    assert delisted["delisting_coverage"]["all_member_bar_gaps_accounted_for"]
    assert delisted["delisting_coverage"]["member_bar_gap_delisted_security_days"] == 1
    assert delisted["daily_coverage"][0]["membership"]["unexplained_without_daily"] == []

    limit_query = {"trade_date": "20231229",
                   "fields": "ts_code,trade_date,pre_close,up_limit,down_limit"}
    limit_manifest = TushareDependencyStore(inputs[0]).publish(
        "stk_limit", query=limit_query, source_fetched_at=datetime.now(timezone.utc),
        frame=pd.DataFrame({"ts_code": ["600000.SH"], "trade_date": ["20231229"],
                            "pre_close": [9.9], "up_limit": [11.0], "down_limit": [9.0]}),
    )
    limit_report = tmp_path / "stk_limit.json"
    limit_report.write_text(json.dumps({
        "kind": "tushare_dependency_fetch", "endpoint": "stk_limit", "status": "published",
        "query_count": 1, "row_count": 1,
        "results": [{"status": "published", "query": limit_query,
                     "generation_id": limit_manifest["generation_id"], "row_count": 1,
                     "data_checksum_sha256": limit_manifest["data_artifact"]["checksum_sha256"]}],
    }), encoding="utf-8")
    with_reference = _MODULE.build_report(
        **kwargs, suspend_d_report=empty_report, delistings_report=delistings_report,
        stk_limit_report=limit_report,
    )
    assert with_reference["record_version"] == 5
    assert with_reference["execution_reference_coverage"]["daily_without_reference_by_suffix"] == {"BJ": 1}
    assert with_reference["execution_reference_coverage"]["active_member_without_reference_security_days"] == 1
    assert with_reference["execution_reference_coverage"]["comparable_pre_close_security_days"] == 1
    assert with_reference["execution_reference_coverage"]["different_pre_close_security_days"] == 0

    factor_query = {"trade_date": "20231229"}
    factor_manifest = TushareDependencyStore(inputs[0]).publish(
        "adj_factor", query=factor_query, source_fetched_at=datetime.now(timezone.utc),
        frame=pd.DataFrame({"ts_code": ["600000.SH"], "trade_date": ["20231229"],
                            "adj_factor": [1.024]}),
    )
    factor_report = tmp_path / "adj_factor.json"
    factor_report.write_text(json.dumps({
        "kind": "tushare_dependency_fetch", "endpoint": "adj_factor", "status": "published",
        "query_count": 1, "row_count": 1,
        "results": [{"status": "published", "query": factor_query,
                     "generation_id": factor_manifest["generation_id"], "row_count": 1,
                     "data_checksum_sha256": factor_manifest["data_artifact"]["checksum_sha256"]}],
    }), encoding="utf-8")
    with_factor = _MODULE.build_report(
        **kwargs, suspend_d_report=empty_report, delistings_report=delistings_report,
        stk_limit_report=limit_report, adj_factor_report=factor_report,
    )
    assert with_factor["record_version"] == 6
    assert with_factor["adjustment_coverage"]["daily_without_adjustment_by_suffix"] == {"BJ": 1}
    assert with_factor["adjustment_coverage"]["active_member_without_adjustment_security_days"] == 1
    assert with_factor["adjustment_coverage"]["invalid_factor_rows"] == 0

    members_path = membership_root / "index_membership/csi-all/2023-12-28/members.csv"
    members_path.write_text("instrument\n600000.XSHG\n", encoding="utf-8")
    with pytest.raises(ContractError, match="tampered index membership bytes"):
        _MODULE.build_report(**kwargs)


def test_source_audit_requires_both_membership_options(tmp_path):
    inputs = _fixture(tmp_path)
    with pytest.raises(ContractError, match="both membership root and universe id"):
        _MODULE.build_report(**_kwargs(inputs), membership_root=tmp_path / "membership")
