"""NAV attribution must reconcile reviewed fills, claims and costs."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from tests.test_backtest_stress import baseline
from tests.test_backtest_v3 import DAYS as V3_DAYS, NAME as V3_NAME, inputs as v3_inputs, run as v3_run
from tests.test_backtest_v4_corporate_action_engine import DAYS, NAME, _inputs
from tests.test_backtest_v5_domestic_individual_tax import _run as run_v5, _v5_inputs
from uq.backtest.engine import BacktestEngine
from uq.backtest.execution_facts import ExecutionFactsStore, RawExecutionPriceStore
from uq.errors import ContractError
from uq.evaluation.attribution import calculate_nav_attribution, evaluate_published_attribution
from uq.research_chain.owning_contracts import BacktestConfigStore


ROOT = Path(__file__).resolve().parents[1]


def test_published_v3_costs_security_and_industry_reconcile_with_nav(tmp_path):
    backtest = baseline(tmp_path)
    report = evaluate_published_attribution(
        backtest_root=tmp_path, backtest_generation=backtest['generation_id'],
    )
    summary = report['summary']
    assert summary['nav_change_cny'] == pytest.approx(-12.)
    assert summary['by_security_pnl_cny'] == {'600000.XSHG': pytest.approx(-12.)}
    assert summary['by_industry_pnl_cny'] == {'bank': pytest.approx(-12.)}
    assert summary['costs_cny']['commission_cny'] == pytest.approx(10.)
    assert summary['costs_cny']['slippage_cny'] == pytest.approx(2.)
    assert sum(day['gross_price_and_entitlement_pnl_cny'] for day in report['daily']) == pytest.approx(0.)
    assert sum(day['execution_and_fee_drag_cny'] for day in report['daily']) == pytest.approx(-12.)
    assert report['source_bindings']['backtest']['generation_id'] == backtest['generation_id']
    assert summary['market_cap_and_style_attribution_status'] == 'unavailable_without_governed_exposures'

    completed = subprocess.run(
        [sys.executable, str(ROOT / 'scripts/evaluate_return_attribution.py'),
         '--backtest-root', str(tmp_path), '--backtest-generation', backtest['generation_id']],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(completed.stdout)['report']['summary'] == summary
    path = tmp_path / 'canonical/bars_daily/v2/date=2025-01-07/data.parquet'
    with path.open('ab') as stream:
        stream.write(b'tampered')
    with pytest.raises(ContractError, match='checksum'):
        evaluate_published_attribution(backtest_root=tmp_path,
                                       backtest_generation=backtest['generation_id'])


def test_unheld_market_wide_fact_rows_do_not_change_attribution(tmp_path):
    from uq.backtest.engine import BacktestResultStore

    backtest = baseline(tmp_path)
    _, frames = BacktestResultStore(tmp_path).read(backtest['generation_id'])
    config = BacktestConfigStore(tmp_path).read_manifest(backtest['backtest_config_generation_id'])
    _, raw = RawExecutionPriceStore(tmp_path).read_window(config['start_date'], config['end_date'])
    _, facts = ExecutionFactsStore(tmp_path).read(config['execution_facts_binding']['generation_id'])
    inputs = dict(config=config, equity=frames['equity_curve'], fills=frames['fills'],
                  raw_prices=raw, corporate_actions=None, daily_metrics=frames['daily_metrics'])
    expected = calculate_nav_attribution(execution_facts=facts, **inputs)
    extra = pd.concat([
        facts.assign(instrument=f'{index:06d}.XSHG')
        for index in range(100, 300)
    ], ignore_index=True)
    observed = calculate_nav_attribution(
        execution_facts=pd.concat([facts, extra], ignore_index=True), **inputs,
    )
    assert observed == expected


def test_industry_exposure_rows_outside_the_attribution_window_are_ignored(tmp_path):
    from uq.backtest.engine import BacktestResultStore

    backtest = baseline(tmp_path)
    _, frames = BacktestResultStore(tmp_path).read(backtest['generation_id'])
    config = BacktestConfigStore(tmp_path).read_manifest(backtest['backtest_config_generation_id'])
    _, raw = RawExecutionPriceStore(tmp_path).read_window(config['start_date'], config['end_date'])
    _, facts = ExecutionFactsStore(tmp_path).read(config['execution_facts_binding']['generation_id'])
    scoped = facts[['date', 'instrument', 'industry']].drop_duplicates()
    extra = scoped.iloc[[0]].copy()
    extra['date'] = '2024-01-01'
    exposure = pd.concat([scoped, extra], ignore_index=True).rename(
        columns={'date': 'datetime'}
    )[['instrument', 'datetime', 'industry']]
    exposure['available_at'] = pd.to_datetime(exposure['datetime']).dt.strftime(
        '%Y-%m-%dT07:00:00Z'
    )
    args = dict(
        config=config, equity=frames['equity_curve'], fills=frames['fills'],
        raw_prices=raw, execution_facts=facts, daily_metrics=frames['daily_metrics'],
    )
    expected = calculate_nav_attribution(**args)
    observed = calculate_nav_attribution(**args, industry_exposures=exposure)
    assert observed["daily"] == expected["daily"]
    assert (
        observed["summary"]["industry_source_status"]
        == "reviewed_exposure_panel_not_historical_pit_verified"
    )
    observed["summary"].pop("industry_source_status")
    expected["summary"].pop("industry_source_status")
    assert observed == expected


def _v4_frames(tmp_path):
    config, prices, facts, events = _inputs(tmp_path)
    _manifest, frames = BacktestEngine(tmp_path).run(
        config=config, portfolio_definition={'generation_id': 'b' * 64},
        weight_partitions={DAYS[0]: pd.DataFrame({'instrument': [NAME], 'weight': [.1]}),
                           DAYS[2]: pd.DataFrame({'instrument': [NAME], 'weight': [0.]}),
                           DAYS[3]: pd.DataFrame({'instrument': [NAME], 'weight': [0.]}),
                           DAYS[4]: pd.DataFrame({'instrument': [NAME], 'weight': [0.]})},
        price_panel=prices, execution_facts=facts, corporate_action_events=events,
    )
    raw = prices.reset_index().rename(columns={'date': 'session_date'})
    return config, frames, raw, facts


def test_v4_dividend_claims_and_settlement_transfer_without_phantom_profit(tmp_path):
    config, frames, raw, facts = _v4_frames(tmp_path)
    report = calculate_nav_attribution(
        config=config, equity=frames['equity_curve'], fills=frames['fills'],
        raw_prices=raw, execution_facts=facts,
        corporate_actions=frames['corporate_actions'],
        daily_metrics=frames['daily_metrics'],
    )
    assert report['summary']['nav_change_cny'] == pytest.approx(0.)
    exdate, paydate = report['daily'][2], report['daily'][4]
    assert exdate['cash_claim_ending_cny'] == pytest.approx(10.)
    assert exdate['stock_claim_ending_cny'] == pytest.approx(330.)
    assert exdate['nav_change_cny'] == pytest.approx(0.)
    assert paydate['cash_settled_cny'] == pytest.approx(10.)
    assert paydate['cash_claim_ending_cny'] == pytest.approx(0.)
    assert paydate['stock_claim_ending_cny'] == pytest.approx(0.)
    assert paydate['nav_change_cny'] == pytest.approx(0.)


def test_v5_dividend_tax_accrual_and_next_session_cash_debit_reconcile(tmp_path):
    config, prices, facts, events, review_path = _v5_inputs(tmp_path)
    manifest, frames = run_v5(tmp_path, config, prices, facts, events, review_path)
    inputs = dict(
        config=config, equity=frames['equity_curve'], fills=frames['fills'],
        raw_prices=prices.reset_index().rename(columns={'date': 'session_date'}),
        execution_facts=facts, corporate_actions=frames['corporate_actions'],
        tax_ledger=frames['dividend_tax_ledger'], daily_metrics=frames['daily_metrics'],
    )
    report = calculate_nav_attribution(**inputs)
    assert report['profile'] == 'backtest_nav_attribution_v2'
    assert report['summary']['dividend_tax_cny'] == pytest.approx(8.)
    assert report['summary']['terminal_dividend_tax_payable_cny'] == 0.
    assert report['summary']['nav_change_cny'] == pytest.approx(
        frames['equity_curve']['portfolio_value'].iloc[-1] - config['initial_capital']
    )
    assert report['daily'][3]['dividend_tax_accrued_cny'] == pytest.approx(8.)
    assert report['daily'][3]['dividend_tax_payable_ending_cny'] == pytest.approx(8.)
    assert report['daily'][4]['dividend_tax_cash_debited_cny'] == pytest.approx(8.)
    assert report['daily'][4]['dividend_tax_payable_ending_cny'] == 0.
    assert sum(day['gross_price_and_entitlement_pnl_cny']
               + day['execution_and_fee_drag_cny']
               - day['dividend_tax_accrued_cny'] for day in report['daily']) == pytest.approx(
        report['summary']['nav_change_cny']
    )

    changed = frames['dividend_tax_ledger'].copy()
    changed.loc[0, 'payable_after_cny'] = 0.
    with pytest.raises(ContractError, match='tax ledger payable does not reconcile'):
        calculate_nav_attribution(**{**inputs, 'tax_ledger': changed})
    changed = frames['dividend_tax_ledger'].copy()
    changed.loc[1, 'cash_delta_cny'] = 0.
    with pytest.raises(ContractError, match='prior-session tax debit is invalid'):
        calculate_nav_attribution(**{**inputs, 'tax_ledger': changed})


def test_realized_price_gain_is_separate_from_execution_and_fee_drag(tmp_path):
    config, prices, facts = v3_inputs(tmp_path)
    prices.loc[(V3_DAYS[2], V3_NAME), ['open', 'close']] = 11.
    _, frames = v3_run(tmp_path, config, prices, facts)
    report = calculate_nav_attribution(
        config=config, equity=frames['equity_curve'], fills=frames['fills'],
        raw_prices=prices.reset_index().rename(columns={'date': 'session_date'}),
        execution_facts=facts, daily_metrics=frames['daily_metrics'],
    )
    gross = sum(day['gross_price_and_entitlement_pnl_cny'] for day in report['daily'])
    drag = sum(day['execution_and_fee_drag_cny'] for day in report['daily'])
    assert gross == pytest.approx(100.)
    assert drag < 0.
    assert report['summary']['nav_change_cny'] == pytest.approx(gross + drag)
    assert report['summary']['by_security_pnl_cny'][V3_NAME] == pytest.approx(gross + drag)


def test_attribution_rejects_invented_cost_cash_or_return_and_marks_unknown_industry(tmp_path):
    backtest = baseline(tmp_path)
    from uq.backtest.engine import BacktestResultStore

    _, frames = BacktestResultStore(tmp_path).read(backtest['generation_id'])
    config = BacktestConfigStore(tmp_path).read_manifest(backtest['backtest_config_generation_id'])
    _, raw = RawExecutionPriceStore(tmp_path).read_window(config['start_date'], config['end_date'])
    _, facts = ExecutionFactsStore(tmp_path).read(config['execution_facts_binding']['generation_id'])
    args = dict(config=config, equity=frames['equity_curve'], fills=frames['fills'],
                raw_prices=raw, execution_facts=facts, daily_metrics=frames['daily_metrics'])
    unknown = facts.copy()
    unknown['industry'] = None
    report = calculate_nav_attribution(**{**args, 'execution_facts': unknown})
    assert report['summary']['by_industry_pnl_cny'] == {}
    assert report['summary']['unclassified_industry_pnl_cny'] == pytest.approx(-12.)

    bad = frames['fills'].copy()
    bad.loc[bad['filled_shares'] > 0, 'slippage_cost'] += 1.
    with pytest.raises(ContractError, match='slippage and impact'):
        calculate_nav_attribution(**{**args, 'fills': bad})
    bad = frames['equity_curve'].copy()
    bad.loc[1, 'cash'] += 1.
    bad.loc[1, 'portfolio_value'] += 1.
    with pytest.raises(ContractError):
        calculate_nav_attribution(**{**args, 'equity': bad})
    bad = frames['daily_metrics'].copy()
    bad.loc[1, 'daily_return'] += .01
    with pytest.raises(ContractError, match='daily return'):
        calculate_nav_attribution(**{**args, 'daily_metrics': bad})
