"""Published NAV attribution must be immutable and recomputable from reviewed inputs."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from tests.test_backtest_stress import baseline
from tests.test_backtest_execution_facts import governed_inputs
from tests.test_backtest_v3 import DAYS, NAME
from tests.test_backtest_v4_corporate_action_engine import MODEL
from tests.test_backtest_v5_domestic_individual_tax import (
    DAYS as V5_DAYS, _run as run_v5, _v5_inputs,
)
from tests.test_research_chain_phase4 import _config_decision, _result_decision
from tests.review_key import REVIEWER_PRIVATE_KEY
from uq.backtest.corporate_actions import (
    ACTION_EVENT_COLUMNS, dividend_coverage_row, rights_issue_coverage_row,
)
from uq.backtest.engine import BacktestEngine, BacktestResultStore
from uq.contracts.gate_contracts import sha256_json
from uq.contracts.model_layer import (
    ModelQualityReviewRegistry, create_reviewed_quality_decision,
)
from uq.errors import ContractError
from uq.evaluation.attribution_store import NavAttributionStore
from uq.evaluation.exposures import evaluate_published_exposures
from uq.research_chain.owning_contracts import (
    BacktestConfigStore, BacktestMarketDatasetStore, FactorExposureStore,
)


ROOT = Path(__file__).resolve().parents[1]


def test_v3_attribution_is_published_recomputed_and_refuses_tampering(tmp_path):
    backtest = baseline(tmp_path)
    store = NavAttributionStore(tmp_path / "reports")
    report = store.publish(
        backtest_root=tmp_path, backtest_generation=backtest["generation_id"],
        project_root=ROOT,
    )
    generation = report["generation_id"]
    assert store.read(generation, backtest_root=tmp_path) == report
    assert store.publish(
        backtest_root=tmp_path, backtest_generation=backtest["generation_id"],
        project_root=ROOT,
    ) == report
    assert report["summary"]["nav_change_cny"] == pytest.approx(-12.)
    assert report["publication_scope"] == "diagnostic_only_no_quality_authorization"

    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts/publish_nav_attribution.py"),
         "--backtest-root", str(tmp_path), "--backtest-generation", backtest["generation_id"],
         "--report-root", str(tmp_path / "reports"), "--project-root", str(ROOT)],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(completed.stdout)["generation_id"] == generation

    path = tmp_path / "reports" / "backtest_nav_attributions" / f"generation={generation}" / "manifest.json"
    original = path.read_bytes()
    changed = json.loads(original)
    changed["summary"]["nav_change_cny"] += 1.
    path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ContractError, match="identity mismatch"):
        store.read(generation, backtest_root=tmp_path)
    path.write_bytes(original)

    changed["generation_id"] = sha256_json({
        key: value for key, value in changed.items() if key != "generation_id"
    })
    forged = path.parent.parent / f"generation={changed['generation_id']}"
    forged.mkdir()
    (forged / "manifest.json").write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ContractError, match="does not recompute"):
        store.read(changed["generation_id"], backtest_root=tmp_path)

    source = tmp_path / "canonical/bars_daily/v2/date=2025-01-07/data.parquet"
    with source.open("ab") as stream:
        stream.write(b"tampered")
    with pytest.raises(ContractError, match="checksum"):
        store.read(generation, backtest_root=tmp_path)


def test_v5_attribution_uses_a_factor_exposure_panel_and_recomputes_it(
    tmp_path,
) -> None:
    config, prices, facts, events, review_path = _v5_inputs(tmp_path)
    backtest, frames = run_v5(tmp_path, config, prices, facts, events, review_path)
    BacktestResultStore(tmp_path).publish(
        backtest,
        frames,
        quality_decision=_result_decision(),
        target_weight_generations=[{
            "decision_date": day,
            "generation_id": "7" * 64,
            "manifest_digest_sha256": "8" * 64,
        } for day in (V5_DAYS[0], V5_DAYS[2], V5_DAYS[3], V5_DAYS[4])],
    )
    exposures = pd.DataFrame([{
        "instrument": NAME,
        "datetime": day,
        "industry": "materials",
        "available_at": f"{day}T00:00:00+08:00",
    } for day in V5_DAYS])
    registry = ModelQualityReviewRegistry().bindings["factor_exposure_panel_v1"]

    def quality_decision(generation_id):
        return create_reviewed_quality_decision(
            binding_type="factor_exposure_panel_v1",
            policy=registry["policy"],
            status="passed",
            checks=[{
                "name": name,
                "threshold": 0,
                "observed": 0,
                "level": "error",
                "result": "passed",
            } for name in registry["allowed_checks"]],
            errors=[],
            warnings=[],
            producer_code_fingerprint="0" * 64,
            private_key_pem=REVIEWER_PRIVATE_KEY,
            subject_generation_id=generation_id,
        )

    exposure = FactorExposureStore(tmp_path).publish(
        exposures,
        controls=["industry"],
        source_id="synthetic-effective-interval-industry",
        source_approval_ref="test-only; historical vintage not verified",
        quality_decision=quality_decision,
    )
    store = NavAttributionStore(tmp_path / "reports")
    report = store.publish(
        backtest_root=tmp_path,
        backtest_generation=backtest["generation_id"],
        project_root=ROOT,
        factor_exposure_generation_id=exposure["generation_id"],
    )
    assert report["record_version"] == 3
    assert set(report["summary"]["by_industry_pnl_cny"]) == {"materials"}
    assert "bank" not in report["summary"]["by_industry_pnl_cny"]
    assert report["summary"]["industry_source_status"] == (
        "reviewed_exposure_panel_not_historical_pit_verified"
    )
    assert report["source_bindings"]["factor_exposure_panel"]["generation_id"] == (
        exposure["generation_id"]
    )
    assert store.read(report["generation_id"], backtest_root=tmp_path) == report


def test_v4_attribution_recomputes_published_event_coverage(tmp_path):
    v3_config, prices, facts = governed_inputs(tmp_path)
    events = pd.DataFrame([
        rights_issue_coverage_row(start_date=DAYS[0], end_date=DAYS[-1],
                                  source_approval_ref="synthetic-rights"),
        dividend_coverage_row(start_date=DAYS[0], end_date=DAYS[-1],
                              source_approval_ref="synthetic-dividends"),
    ], columns=ACTION_EVENT_COLUMNS)
    action = BacktestMarketDatasetStore(tmp_path).publish(
        events, dataset_type="corporate_action_events",
        window_start=date.fromisoformat(DAYS[0]), window_end=date.fromisoformat(DAYS[-1]),
        sources={"fixture": "synthetic"}, producer="test",
    )
    config = dict(v3_config)
    config.update({
        "contract_version": 4, "corporate_action_binding": {
            "dataset_type": "corporate_action_events",
            "dataset_generation_id": action["generation_id"],
            "data_checksum_sha256": action["data_checksum_sha256"],
        }, "corporate_action_model": MODEL,
        "generation_id": "0" * 64, "manifest_digest_sha256": "0" * 64,
        "quality_report_checksum_sha256": "0" * 64,
    })
    config = BacktestConfigStore(tmp_path).publish(config, quality_decision=_config_decision())
    targets = {
        DAYS[0]: pd.DataFrame({"instrument": [NAME], "weight": [.1]}),
        DAYS[1]: pd.DataFrame({"instrument": [NAME], "weight": [0.]}),
    }
    manifest, frames = BacktestEngine(tmp_path).run(
        config=config, portfolio_definition={"generation_id": "b" * 64},
        weight_partitions=targets, price_panel=prices, execution_facts=facts,
        corporate_action_events=events,
    )
    BacktestResultStore(tmp_path).publish(
        manifest, frames, quality_decision=_result_decision(),
        target_weight_generations=[{
            "decision_date": day, "generation_id": "7" * 64,
            "manifest_digest_sha256": "8" * 64,
        } for day in targets],
    )
    store = NavAttributionStore(tmp_path / "reports")
    report = store.publish(
        backtest_root=tmp_path, backtest_generation=manifest["generation_id"],
        project_root=ROOT,
    )
    assert "corporate_action" in report["source_bindings"]
    assert store.read(report["generation_id"], backtest_root=tmp_path) == report


def test_v5_tax_attribution_v2_round_trip_and_forged_tax_rejected(tmp_path):
    config, prices, facts, events, review_path = _v5_inputs(tmp_path)
    manifest, frames = run_v5(tmp_path, config, prices, facts, events, review_path)
    BacktestResultStore(tmp_path).publish(
        manifest, frames, quality_decision=_result_decision(),
        target_weight_generations=[{
            'decision_date': day, 'generation_id': '7' * 64,
            'manifest_digest_sha256': '8' * 64,
        } for day in (V5_DAYS[0], V5_DAYS[2], V5_DAYS[3], V5_DAYS[4])],
    )
    store = NavAttributionStore(tmp_path / 'reports')
    report = store.publish(
        backtest_root=tmp_path, backtest_generation=manifest['generation_id'],
        project_root=ROOT,
    )
    assert report['record_version'] == 2
    assert report['summary']['dividend_tax_cny'] == pytest.approx(8.)
    assert report['source_bindings']['dividend_tax_review'] == config['dividend_tax_review_binding']
    assert store.read(report['generation_id'], backtest_root=tmp_path) == report
    exposure = evaluate_published_exposures(
        backtest_root=tmp_path, backtest_generation=manifest['generation_id'],
    )
    assert exposure['profile'] == 'actual_v5_position_exposures_v1'
    assert exposure['source_bindings']['dividend_tax_review'] == config['dividend_tax_review_binding']

    changed = json.loads(json.dumps(report))
    changed['summary']['dividend_tax_cny'] = 0.
    changed['generation_id'] = sha256_json({
        key: value for key, value in changed.items() if key != 'generation_id'
    })
    directory = (tmp_path / 'reports' / 'backtest_nav_attributions'
                 / f"generation={changed['generation_id']}")
    directory.mkdir()
    (directory / 'manifest.json').write_text(json.dumps(changed), encoding='utf-8')
    with pytest.raises(ContractError, match='does not recompute'):
        store.read(changed['generation_id'], backtest_root=tmp_path)


def test_attribution_store_refuses_symlinked_generation(tmp_path):
    store = NavAttributionStore(tmp_path / "reports")
    family = tmp_path / "reports" / "backtest_nav_attributions"
    family.mkdir(parents=True)
    (family / ("generation=" + "a" * 64)).symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ContractError, match="symbolic link"):
        store.read("a" * 64, backtest_root=tmp_path)


def test_attribution_store_accepts_root_spelled_through_symlink(tmp_path):
    backtest = baseline(tmp_path)
    actual = tmp_path / "actual-reports"
    actual.mkdir()
    link = tmp_path / "reports-link"
    link.symlink_to(actual, target_is_directory=True)
    store = NavAttributionStore(link)
    report = store.publish(
        backtest_root=tmp_path, backtest_generation=backtest["generation_id"],
        project_root=ROOT,
    )
    assert store.read(report["generation_id"], backtest_root=tmp_path) == report
