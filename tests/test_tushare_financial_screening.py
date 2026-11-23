"""Financial candidate screening binds reviewed inputs and preserves missingness."""
from __future__ import annotations

import pandas as pd
import pytest
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

from tests.test_tushare_financial_candidates import DATES, _build, _sources
from uq.contracts.gate_contracts import sha256_json, validate_contract
from uq.errors import ContractError
from uq.evaluation import tushare_financial_screening as screening
from uq.evaluation.tushare_financial_screening import build_financial_candidate_screen_report
from uq.models.tushare_financial_candidates import (
    FinancialFactorCandidateStore, financial_factor_rows_sha256,
)


ROOT = Path(__file__).resolve().parents[1]


def _label_manifest():
    return {
        "generation_id": "a" * 64,
        "manifest_digest_sha256": "b" * 64,
        "data_checksum_sha256": "c" * 64,
        "formula_sha256": "d" * 64,
        "horizon_trading_days": 2,
    }


def _labels(panel):
    return pd.DataFrame({
        "instrument": panel["instrument"],
        "decision_date": panel["decision_date"],
        "label": [.01, -.02, .03],
    })


def _report(tmp_path, monkeypatch):
    ids, bars = _sources(tmp_path)
    bundle = _build(tmp_path, ids, bars)
    monkeypatch.setattr(screening, "capture_environment", lambda _root: {
        "code_fingerprint": "e" * 64,
        "environment_lock_digest_sha256": "f" * 64,
    })
    return bundle, build_financial_candidate_screen_report(
        candidate_manifest=bundle.manifest, factor_panel=bundle.factors,
        label_manifest=_label_manifest(), labels=_labels(bundle.factors),
        project_root=tmp_path, top_n=1,
    )


def test_financial_screen_binds_sources_calendar_labels_and_null_coverage(tmp_path, monkeypatch):
    bundle, report = _report(tmp_path, monkeypatch)
    assert report["window"] == {
        "start_date": DATES[0].isoformat(), "end_date": DATES[-1].isoformat(),
        "session_count": 3,
    }
    assert report["input_bindings"]["candidate_bundle"]["generation_id"] == bundle.manifest["generation_id"]
    assert report["input_bindings"]["label"]["generation_id"] == "a" * 64
    assert report["strict_pit_eligible"] is False
    assert report["historical_vintage_verified"] is False
    assert report["source_coverage_verified"] is False
    assert {row["feature"] for row in report["feature_summary"]} == set(screening.FEATURES)
    assert all(row["rank_ic"] is None for row in report["daily"])
    validate_contract("tushare_financial_candidate_screen_report.v1.json", report)


@pytest.mark.parametrize("change,match", [
    ("same_day_announcement", "announcement timing"),
    ("unavailable_with_value", "unavailable financial row"),
    ("wrong_calendar", "bound calendar"),
    ("wrong_manifest", "identity mismatch"),
    ("factor_row_mismatch", "factor rows differ"),
    ("cost_without_binding", "reviewed config binding"),
])
def test_financial_screen_refuses_bad_binding_or_timing(tmp_path, monkeypatch, change, match):
    ids, bars = _sources(tmp_path)
    bundle = _build(tmp_path, ids, bars)
    panel = bundle.factors.copy()
    manifest = dict(bundle.manifest)
    options = {}
    if change == "same_day_announcement":
        panel.loc[1, "statement_announced_on"] = DATES[1].isoformat()
    elif change == "unavailable_with_value":
        panel.loc[1, "source_status"] = "no_common_visible_report"
    elif change == "wrong_calendar":
        panel.loc[0, "decision_date"] = "2025-04-29"
    elif change == "wrong_manifest":
        manifest["generation_id"] = "0" * 64
    elif change == "factor_row_mismatch":
        panel.loc[1, "profit_cash_conversion"] += 1.
    elif change == "cost_without_binding":
        options["cost_proxy_bps_per_one_way_turnover"] = 5.
    if change in {"same_day_announcement", "unavailable_with_value", "wrong_calendar"}:
        manifest["factor_rows_sha256"] = financial_factor_rows_sha256(panel)
        manifest["generation_id"] = sha256_json({
            key: value for key, value in manifest.items() if key != "generation_id"
        })
    monkeypatch.setattr(screening, "capture_environment", lambda _root: {
        "code_fingerprint": "e" * 64,
        "environment_lock_digest_sha256": "f" * 64,
    })
    with pytest.raises(ContractError, match=match):
        build_financial_candidate_screen_report(
            candidate_manifest=manifest, factor_panel=panel,
            label_manifest=_label_manifest(), labels=_labels(bundle.factors),
            project_root=tmp_path, top_n=1, **options,
        )


def test_financial_screen_cli_reads_candidate_and_refuses_overwrite(tmp_path, monkeypatch, capsys):
    ids, bars = _sources(tmp_path)
    bundle = _build(tmp_path, ids, bars)
    candidate_root = tmp_path / "candidate"
    manifest = FinancialFactorCandidateStore(candidate_root).publish(bundle)
    spec = importlib.util.spec_from_file_location(
        "screen_tushare_financial_candidates", ROOT / "scripts/screen_tushare_financial_candidates.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "LabelStore", lambda _root: SimpleNamespace(
        read_frame=lambda _generation: (_label_manifest(), _labels(bundle.factors))
    ))
    monkeypatch.setattr(screening, "capture_environment", lambda _root: {
        "code_fingerprint": "e" * 64,
        "environment_lock_digest_sha256": "f" * 64,
    })
    destination = tmp_path / "screen.json"
    args = [
        "--candidate-root", str(candidate_root), "--candidate-generation", manifest["generation_id"],
        "--source-root", str(tmp_path / "raw"), "--bars-root", str(bars),
        "--label-root", str(tmp_path / "labels"), "--label-generation", "a" * 64,
        "--project-root", str(ROOT), "--top-n", "1", "--out", str(destination),
    ]
    assert module.main(args) == 0
    assert json.loads(destination.read_text(encoding="utf-8"))["source_coverage_verified"] is False
    assert module.main(args) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["status"] == "screen_rejected"
