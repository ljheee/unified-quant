"""Domestic-individual v5 account binds issuer income and sale-time tax."""

from __future__ import annotations

import copy
from datetime import date
import hashlib
import json

import pandas as pd
import pytest

from uq.backtest.engine import BacktestEngine, BacktestResultStore
from uq.backtest.execution_facts import RawExecutionPriceStore
from uq.backtest.corporate_actions import (
    ACTION_EVENT_COLUMNS, special_action_coverage_row,
    dividend_resolution_coverage_row, pure_share_cash_coverage_row,
)
from uq.contracts.model_layer import ModelContractLoader
from uq.errors import ContractError
from uq.evaluation.report import _verified_result
from uq.research_chain.owning_contracts import BacktestConfigStore, BacktestMarketDatasetStore
from tests.test_backtest_v4_corporate_action_engine import DAYS, NAME, _inputs
from tests.test_research_chain_phase4 import _config_decision, _result_decision


TAX_MODEL = {
    "account_class": "domestic_individual_ordinary_a_share",
    "tax_payable_rule": "sale_day_end_of_session",
    "cash_debit_rule": "next_session_before_orders",
    "spendable_cash_rule": "reserve_accrued_tax_on_sale_day",
}


def _v5_inputs(root, *, dataset_version="6.0.0"):
    v4, prices, facts, events = _inputs(root)
    from tests.test_backtest_execution_facts import publish_raw

    publish_raw(root, prices)
    events = pd.concat([events, pd.DataFrame([
        special_action_coverage_row(
            start_date=DAYS[0], end_date=DAYS[-1], source_approval_ref="test-special"),
        dividend_resolution_coverage_row(
            start_date=DAYS[0], end_date=DAYS[-1], source_approval_ref="dividend-review-2025-01",
            review_digest="c" * 64),
        pure_share_cash_coverage_row(
            start_date=DAYS[0], end_date=DAYS[-1], source_approval_ref="dividend-review-2025-01",
            review_digest="d" * 64),
    ])], ignore_index=True)[ACTION_EVENT_COLUMNS]
    published_panel = BacktestMarketDatasetStore(root).publish(
        events, dataset_type="corporate_action_events",
        window_start=date.fromisoformat(DAYS[0]), window_end=date.fromisoformat(DAYS[-1]),
        sources={"fixture": "synthetic-bonus-tax"}, producer="test",
        dataset_version=dataset_version,
    )
    published_calendar = BacktestMarketDatasetStore(root).publish(
        pd.DataFrame({"date": DAYS, "instrument": ["__calendar__"] * len(DAYS)}),
        dataset_type="calendar", window_start=date.fromisoformat(DAYS[0]),
        window_end=date.fromisoformat(DAYS[-1]),
        sources={"fixture": "synthetic-bonus-tax"}, producer="test",
    )
    notice = root / "review" / "notice.txt"
    notice.parent.mkdir()
    notice.write_bytes(b"synthetic issuer notice: gross cash 0.2, bonus 0.2, face CNY 1")
    event_id = "a" * 64
    document = {
        "review_version": 1, "account_class": TAX_MODEL["account_class"],
        "window_start": DAYS[0], "window_end": DAYS[-1],
        "event_panel_generation_id": published_panel["generation_id"],
        "event_panel_checksum_sha256": published_panel["data_checksum_sha256"],
        "source_approval_ref": "synthetic-review-only",
        "decisions": [{
            "event_id": event_id, "instrument": NAME,
            "record_date": DAYS[1], "ex_date": DAYS[2],
            "gross_cash_per_share": .2, "bonus_shares_per_share": .2,
            "bonus_face_value_cny": 1., "issuer_notice_date": DAYS[0],
            "source_document_path": "notice.txt",
            "source_document_sha256": hashlib.sha256(notice.read_bytes()).hexdigest(),
        }],
    }
    review_path = notice.parent / "tax-review.json"
    review_path.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")
    v5 = copy.deepcopy(v4)
    v5.update({
        "contract_version": 5,
        "backtest_name": "v5-domestic-individual-tax",
        "dividend_tax_account_model": TAX_MODEL,
        "dividend_tax_review_binding": {
            "account_class": TAX_MODEL["account_class"], "review_version": 1,
            "review_sha256": hashlib.sha256(review_path.read_bytes()).hexdigest(),
            "event_panel_generation_id": document["event_panel_generation_id"],
            "event_panel_checksum_sha256": document["event_panel_checksum_sha256"],
        },
        "corporate_action_binding": {
            "dataset_type": "corporate_action_events",
            "dataset_generation_id": published_panel["generation_id"],
            "data_checksum_sha256": published_panel["data_checksum_sha256"],
        },
        "calendar_binding": {
            "generation_id": published_calendar["generation_id"],
            "checksum_sha256": published_calendar["data_checksum_sha256"],
        },
        "price_source_binding": RawExecutionPriceStore(root).read_window(DAYS[0], DAYS[-1])[0],
    })
    v5["generation_id"] = "0" * 64
    v5["manifest_digest_sha256"] = "0" * 64
    v5["quality_report_checksum_sha256"] = "0" * 64
    v5 = BacktestConfigStore(root).publish(v5, quality_decision=_config_decision())
    ModelContractLoader.validate("backtest_config_v5", v5)
    return v5, prices, facts, events, review_path


def _run(root, config, prices, facts, events, review_path):
    weights = {
        DAYS[0]: pd.DataFrame({"instrument": [NAME], "weight": [.1]}),
        DAYS[2]: pd.DataFrame({"instrument": [NAME], "weight": [0.]}),
        DAYS[3]: pd.DataFrame({"instrument": [NAME], "weight": [0.]}),
        DAYS[4]: pd.DataFrame({"instrument": [NAME], "weight": [0.]}),
    }
    return BacktestEngine(root).run(
        config=config, portfolio_definition={"generation_id": "b" * 64},
        weight_partitions=weights, price_panel=prices, execution_facts=facts,
        corporate_action_events=events, tax_review_path=review_path,
    )


@pytest.mark.parametrize("dataset_version", ["6.0.0", "7.0.0"])
def test_v5_gross_dividend_bonus_tax_payable_and_result_round_trip(tmp_path, dataset_version):
    config, prices, facts, events, review_path = _v5_inputs(
        tmp_path, dataset_version=dataset_version,
    )
    manifest, frames = _run(tmp_path, config, prices, facts, events, review_path)
    equity = frames["equity_curve"].set_index("date")
    assert equity.loc[DAYS[2], "cash_receivable"] == pytest.approx(20.)
    assert equity.loc[DAYS[3], "cash"] == pytest.approx(9660.)
    assert equity.loc[DAYS[3], "dividend_tax_payable"] == pytest.approx(8.)
    assert equity.loc[DAYS[3], "spendable_cash"] == pytest.approx(9652.)
    assert equity.loc[DAYS[3], "portfolio_value"] == pytest.approx(10002.)
    assert equity.loc[DAYS[4], "cash"] == pytest.approx(9672.)
    assert equity.loc[DAYS[4], "dividend_tax_payable"] == 0.
    assert manifest["summary_metrics"]["total_dividend_tax_cny"] == pytest.approx(8.)
    assert manifest["summary_metrics"]["terminal_dividend_tax_payable_cny"] == 0.
    assert frames["dividend_tax_ledger"]["event"].tolist() == [
        "sale_day_tax_accrual", "prior_session_tax_debit",
    ]
    assert manifest["terminal_dividend_tax_book_state"]["events"][0]["bonus_shares"] == 20
    assert manifest["terminal_dividend_tax_book_state"]["events"][0]["capitalization_shares"] == 30
    BacktestResultStore(tmp_path).publish(
        manifest, frames, quality_decision=_result_decision(),
        target_weight_generations=[{
            "decision_date": day, "generation_id": "7" * 64,
            "manifest_digest_sha256": "8" * 64,
        } for day in (DAYS[0], DAYS[2], DAYS[3], DAYS[4])],
    )
    restored, artifacts = BacktestResultStore(tmp_path).read(manifest["generation_id"])
    assert restored["contract_version"] == 5
    pd.testing.assert_frame_equal(artifacts["dividend_tax_ledger"], frames["dividend_tax_ledger"])
    reviewed, reviewed_config, _reviewed_frames = _verified_result(
        tmp_path, manifest["generation_id"],
    )
    assert reviewed["generation_id"] == manifest["generation_id"]
    assert reviewed_config["dividend_tax_review_binding"] == config["dividend_tax_review_binding"]


def test_v5_rejects_missing_or_changed_issuer_review(tmp_path):
    config, prices, facts, events, review_path = _v5_inputs(tmp_path)
    with pytest.raises(ContractError, match="requires a domestic-individual tax review"):
        _run(tmp_path, config, prices, facts, events, None)
    review_path.write_text(review_path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ContractError, match="tax review differs from config binding"):
        _run(tmp_path, config, prices, facts, events, review_path)


def test_v5_final_session_sale_keeps_payable_in_terminal_nav(tmp_path):
    config, prices, facts, events, review_path = _v5_inputs(tmp_path)
    manifest, frames = BacktestEngine(tmp_path).run(
        config=config, portfolio_definition={"generation_id": "b" * 64},
        weight_partitions={
            DAYS[0]: pd.DataFrame({"instrument": [NAME], "weight": [.1]}),
            DAYS[4]: pd.DataFrame({"instrument": [NAME], "weight": [0.]}),
        },
        price_panel=prices, execution_facts=facts, corporate_action_events=events,
        tax_review_path=review_path,
    )
    terminal = frames["equity_curve"].iloc[-1]
    assert terminal["cash"] == pytest.approx(10010.)
    assert terminal["dividend_tax_payable"] == pytest.approx(8.)
    assert terminal["spendable_cash"] == pytest.approx(10002.)
    assert terminal["portfolio_value"] == pytest.approx(10002.)
    assert manifest["summary_metrics"]["terminal_dividend_tax_payable_cny"] == 8.
    assert frames["dividend_tax_ledger"]["event"].tolist() == ["sale_day_tax_accrual"]


def test_v5_unheld_bonus_event_does_not_create_taxable_income(tmp_path):
    config, prices, facts, events, review_path = _v5_inputs(tmp_path)
    manifest, frames = BacktestEngine(tmp_path).run(
        config=config, portfolio_definition={"generation_id": "b" * 64},
        weight_partitions={DAYS[0]: pd.DataFrame({"instrument": [NAME], "weight": [0.]})},
        price_panel=prices, execution_facts=facts, corporate_action_events=events,
        tax_review_path=review_path,
    )
    assert manifest["summary_metrics"]["total_dividend_tax_cny"] == 0.
    assert manifest["terminal_dividend_tax_book_state"]["events"][0]["bonus_shares"] == 0
    assert frames["equity_curve"]["dividend_tax_payable"].eq(0).all()


@pytest.mark.parametrize("dataset_version", ["6.0.0", "7.0.0"])
def test_v4_account_cannot_consume_bonus_tax_panel(tmp_path, dataset_version):
    config, prices, facts, events, _review_path = _v5_inputs(
        tmp_path, dataset_version=dataset_version,
    )
    legacy = copy.deepcopy(config)
    legacy["contract_version"] = 4
    del legacy["dividend_tax_review_binding"]
    del legacy["dividend_tax_account_model"]
    legacy["generation_id"] = "0" * 64
    legacy["manifest_digest_sha256"] = "0" * 64
    legacy["quality_report_checksum_sha256"] = "0" * 64
    legacy = BacktestConfigStore(tmp_path).publish(legacy, quality_decision=_config_decision())
    with pytest.raises(ContractError, match="event panel differs from config binding"):
        BacktestEngine(tmp_path).run(
            config=legacy, portfolio_definition={"generation_id": "b" * 64},
            weight_partitions={DAYS[0]: pd.DataFrame({"instrument": [NAME], "weight": [.1]})},
            price_panel=prices, execution_facts=facts, corporate_action_events=events,
        )
