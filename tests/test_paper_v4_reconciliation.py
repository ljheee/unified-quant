"""V4 reconciliation reads actual v2 paper and v4 backtest publications."""
from __future__ import annotations

import copy
import importlib.util
import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from tests.test_backtest_v4_corporate_action_engine import _inputs
from tests.test_paper_v4_stage_adapter import _plan, _risk_source, _stage
from tests.test_paper_corporate_action_book import _panel
from tests.test_portfolio_layer import _make_quality_decision
from tests.test_research_chain_phase4 import _config_decision, _result_decision
from uq.backtest.engine import BacktestEngine, BacktestResultStore
from uq.backtest.corporate_actions import (
    ACTION_EVENT_COLUMNS, special_action_coverage_row, special_action_exclusion_row,
)
from uq.backtest.execution_facts import ExecutionFactsStore
from uq.errors import ContractError
from uq.evaluation.paper_v4_reconciliation import (
    _same_action_inputs, compare_published_v4_paper_backtest_window,
)
from uq.portfolio.builder import TargetWeightStore
from uq.research_chain.owning_contracts import BacktestConfigStore, BacktestMarketDatasetStore
from uq.research_chain.resolver import FileResearchRunStore


FILL_BUDGET = {
    "maximum_unmatched_orders": 10,
    "maximum_requested_quantity_gap": 10000,
    "maximum_filled_quantity_gap": 10000,
    "maximum_execution_price_gap_bps": 10000.,
    "maximum_fee_gap_cny": 10000.,
}
ACCOUNT_BUDGET = {
    "maximum_cash_gap": 100000.,
    "maximum_cash_receivable_cny_gap": 100000.,
    "maximum_stock_receivable_value_cny_gap": 100000.,
    "maximum_holdings_value_cny_gap": 100000.,
    "maximum_portfolio_value_cny_gap": 100000.,
}


def test_reconciliation_refuses_same_excluded_name_with_different_special_source(tmp_path):
    start, end = "2025-01-02", "2025-01-08"

    def publish(root: Path, source_id: str) -> dict:
        panel = pd.concat([_panel(), pd.DataFrame([
            special_action_coverage_row(
                start_date=start, end_date=end, source_approval_ref="special-review",
            ),
            special_action_exclusion_row(
                instrument="000002.SZ", ex_date="2025-01-03",
                source_announcement_date=start, source_record_id=source_id,
                source_approval_ref="special-review", reason="bankruptcy_restructuring",
                start_date=start, end_date=end,
            ),
        ], columns=ACTION_EVENT_COLUMNS)], ignore_index=True)[ACTION_EVENT_COLUMNS]
        manifest = BacktestMarketDatasetStore(root).publish(
            panel, dataset_type="corporate_action_events",
            window_start=date.fromisoformat(start), window_end=date.fromisoformat(end),
            sources={"fixture": "special"}, producer="test", dataset_version="3.0.0",
        )
        return {"dataset_generation_id": manifest["generation_id"],
                "data_checksum_sha256": manifest["data_checksum_sha256"]}

    left, right = tmp_path / "backtest", tmp_path / "paper"
    left_binding = publish(left, "f" * 64)
    right_binding = publish(right, "e" * 64)
    with pytest.raises(ContractError, match="corporate-action inputs differ"):
        _same_action_inputs(left, right, left_binding, right_binding, start=start, end=end)


def _published_pair(root: Path, event: dict | None = None):
    adapter, portfolio, qualities, days = _stage(root, event)
    target_root = root / "targets"
    for day in days[:-1]:
        manifest = portfolio.target_weight_manifests[day]
        manifest["run_id"] = "00000000-0000-4000-8000-000000000000"
        TargetWeightStore(target_root).publish(
            manifest, portfolio.target_weight_frames[day],
            quality_decision=_make_quality_decision(),
        )
    adapter.template["initial_state"]["holdings"] = []
    adapter.template["initial_state"]["cash"] = 10000.
    (root / "runs").mkdir()
    paper = adapter.run(
        _plan(), portfolio_stage_result=portfolio, decision_dates=days[:-1],
        market=adapter.market, quality_decisions=qualities,
        run_store=FileResearchRunStore(root / "runs"), risk_decision_source=_risk_source(),
        runner_identity={"code_fingerprint": "e" * 64,
                         "environment_profile": "locked-test",
                         "lock_digest_sha256": "f" * 64},
        created_at="2026-01-01T00:00:00+00:00",
    )
    backtest_root = root / "actions"
    template, _, _, _ = _inputs(root / "v4-template")
    config = copy.deepcopy(template)
    config["start_date"], config["end_date"] = days[0], days[-1]
    config["backtest_name"] = "paper-v4-reconciliation-test"
    config["initial_capital"] = 10000.
    action_calendar = adapter.market.v4_action_calendar_binding()
    config["calendar_binding"] = {
        "generation_id": action_calendar["dataset_generation_id"],
        "checksum_sha256": action_calendar["data_checksum_sha256"],
    }
    config["price_source_binding"] = adapter.market.bindings()["bars_daily_v2"]
    config["corporate_action_binding"] = adapter.market.v4_action_binding()
    config["execution_facts_binding"] = adapter.market.v4_execution_facts_binding()
    for field in ("generation_id", "manifest_digest_sha256", "quality_report_checksum_sha256"):
        config[field] = "0" * 64
    config = BacktestConfigStore(backtest_root).publish(
        config, quality_decision=_config_decision(),
    )
    prices = pd.DataFrame([
        {"date": day, "instrument": "000001.XSHE", "open": 10.,
         "close": 10., "volume": 100000.}
        for day in days
    ]).set_index(["date", "instrument"])
    _, facts = ExecutionFactsStore(backtest_root).read(
        config["execution_facts_binding"]["generation_id"])
    action = config["corporate_action_binding"]
    events = BacktestMarketDatasetStore(backtest_root).read_frame(
        action["dataset_generation_id"], action["data_checksum_sha256"],
        dataset_type="corporate_action_events",
    )
    backtest, artifacts = BacktestEngine(backtest_root).run(
        config=config, portfolio_definition=portfolio.definition_manifest,
        weight_partitions=portfolio.target_weight_frames,
        price_panel=prices, execution_facts=facts, corporate_action_events=events,
    )
    BacktestResultStore(backtest_root).publish(
        backtest, artifacts, quality_decision=_result_decision(),
        target_weight_generations=[{
            "decision_date": day,
            "generation_id": portfolio.target_weight_manifests[day]["generation_id"],
            "manifest_digest_sha256": portfolio.target_weight_manifests[day]["manifest_digest_sha256"],
        } for day in days[:-1]],
    )
    pairs = [
        {"execution_result_generation_id": paper.bindings[index + 2]["generation_id"],
         "paper_portfolio_state_generation_id": paper.bindings[index + 3]["generation_id"]}
        for index in range(0, len(paper.bindings), 4)
    ]
    return backtest, adapter, pairs, target_root


def _compare(root: Path, backtest: dict, pairs: list[dict], target_root: Path,
             **overrides):
    arguments = {
        "backtest_root": root / "actions",
        "backtest_generation": backtest["generation_id"],
        "paper_root": root / "paper", "paper_pairs": pairs,
        "paper_action_root": root / "actions", "paper_market_root": root / "market",
        "target_root": target_root, "fill_budget": FILL_BUDGET,
        "account_budget": ACCOUNT_BUDGET,
    }
    return compare_published_v4_paper_backtest_window(**{**arguments, **overrides})


def test_v4_comparison_reads_real_paper_backtest_and_target_stores(tmp_path: Path) -> None:
    backtest, adapter, pairs, target_root = _published_pair(tmp_path)
    report = _compare(tmp_path, backtest, pairs[::-1], target_root)
    assert report["coverage_complete"] is True
    assert report["expected_decision_dates"] == ["2026-01-05", "2026-01-06"]
    assert report["fill_metrics"]["orders_compared"] > 0
    assert len(report["daily"]) == 2
    assert report["budget_status"] == "within_declared_budget"
    assert report["account_maximum_gaps"]["cash"] == pytest.approx(5.)
    assert report["daily"][1]["source_bindings"]["previous_paper_state"]["generation_id"] == (
        pairs[0]["paper_portfolio_state_generation_id"]
    )
    assert report["daily"][0]["source_bindings"]["execution_result"]["generation_id"] == (
        pairs[0]["execution_result_generation_id"]
    )
    strict = {key: 0. for key in ACCOUNT_BUDGET}
    assert _compare(tmp_path, backtest, pairs, target_root,
                    account_budget=strict)["budget_status"] == "exceeds_declared_budget"


def test_v4_reconciliation_rejects_missing_day_and_tampered_paper(tmp_path: Path) -> None:
    backtest, adapter, pairs, target_root = _published_pair(tmp_path)
    with pytest.raises(ContractError, match="cover every backtest decision"):
        _compare(tmp_path, backtest, pairs[:1], target_root)
    with pytest.raises(ContractError, match="duplicated"):
        _compare(tmp_path, backtest, [pairs[0], pairs[0]], target_root)
    with pytest.raises(ContractError, match="pairs are malformed"):
        _compare(tmp_path, backtest, [{**pairs[0], "execution_result_generation_id": None},
                                       pairs[1]], target_root)
    with pytest.raises(ContractError, match="five account budgets"):
        _compare(tmp_path, backtest, pairs, target_root, account_budget={})
    result_id = pairs[0]["execution_result_generation_id"]
    path = (tmp_path / "paper" / "execution-results-v2")
    data = next(path.rglob(f"generation={result_id}/data.parquet"))
    with data.open("ab") as stream:
        stream.write(b"tampered")
    with pytest.raises(ContractError, match="checksum"):
        _compare(tmp_path, backtest, pairs, target_root)


def test_v4_reconciliation_checks_dividend_receivables_and_input_parity(tmp_path: Path) -> None:
    event = _panel().loc[lambda rows: rows["event_type"] == "dividend"].iloc[0].to_dict()
    event.update({
        "instrument": "000001.XSHE", "record_date": "2026-01-06",
        "ex_date": "2026-01-07", "pay_date": "2026-01-08",
        "div_listdate": "2026-01-08", "source_announcement_date": "2026-01-05",
        "implementation_announcement_date": "2026-01-06",
        "stock_div_per_share": .1,
    })
    backtest, adapter, pairs, target_root = _published_pair(tmp_path, event)
    report = _compare(tmp_path, backtest, pairs, target_root)
    assert report["daily"][-1]["account"]["cash_receivable_cny"]["paper"] > 0
    assert report["daily"][-1]["account"]["stock_receivable_value_cny"]["paper"] > 0
    assert report["daily"][-1]["account"]["cash_receivable_cny"]["absolute_gap"] == 0
    assert report["daily"][-1]["account"]["stock_receivable_value_cny"]["absolute_gap"] == 0
    action = adapter.market.v4_action_binding()
    frame = BacktestMarketDatasetStore(tmp_path / "actions").read_frame(
        action["dataset_generation_id"], action["data_checksum_sha256"],
        dataset_type="corporate_action_events",
    )
    altered = frame.copy()
    altered.loc[altered["event_type"] == "dividend", "cash_div_after_tax"] += .1
    alternate_root = tmp_path / "alternate-actions"
    alternate = BacktestMarketDatasetStore(alternate_root).publish(
        altered, dataset_type="corporate_action_events",
        window_start=date(2026, 1, 5), window_end=date(2026, 1, 7),
        sources={"fixture": "alternate-dividend"}, producer="test",
    )
    from uq.evaluation.paper_v4_reconciliation import _same_action_inputs
    with pytest.raises(ContractError, match="inputs differ"):
        _same_action_inputs(
            tmp_path / "actions", alternate_root, action,
            {"dataset_generation_id": alternate["generation_id"],
             "data_checksum_sha256": alternate["data_checksum_sha256"]},
            start="2026-01-05", end="2026-01-07",
        )


def test_v4_reconciliation_cli_reads_published_pairs(tmp_path: Path, capsys) -> None:
    backtest, _, pairs, target_root = _published_pair(tmp_path)
    pairs_path = tmp_path / "pairs.json"
    fills_path = tmp_path / "fill-budget.json"
    account_path = tmp_path / "account-budget.json"
    for path, document in ((pairs_path, pairs), (fills_path, FILL_BUDGET),
                           (account_path, ACCOUNT_BUDGET)):
        path.write_text(json.dumps(document), encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts/reconcile_paper_backtest.py"
    spec = importlib.util.spec_from_file_location("reconcile_paper_backtest", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    args = [
        "--backtest-root", str(tmp_path / "actions"),
        "--backtest-generation", backtest["generation_id"],
        "--paper-root", str(tmp_path / "paper"),
        "--paper-pairs-json", str(pairs_path),
        "--paper-action-root", str(tmp_path / "actions"),
        "--paper-market-root", str(tmp_path / "market"),
        "--target-root", str(target_root),
        "--budget-json", str(fills_path),
        "--account-budget-json", str(account_path),
    ]
    assert module.main(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["status"] == "diagnostic_ready"
    assert response["report"]["profile"] == "paper_backtest_v4_account_difference_v1"
    args.remove("--paper-market-root")
    args.remove(str(tmp_path / "market"))
    assert module.main(args) == 2
    assert "requires paper action/market roots" in capsys.readouterr().out
