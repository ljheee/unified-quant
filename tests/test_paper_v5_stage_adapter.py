"""Continuous v3 paper stage with an issuer-reviewed domestic-individual account."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from tests.test_backtest_v4_corporate_action_engine import NAME
from tests.test_backtest_v5_domestic_individual_tax import DAYS
from tests.test_paper_execution_research_stage_runner import (
    _plan, _risk_source, _target_manifest,
)
from tests.test_paper_v3_stores import _environment, _review
from uq.errors import ContractError
from uq.execution.market_dataset_publisher import MarketDatasetPublisher
from uq.execution.market_source import PublishedPaperV5MarketData
from uq.execution.stores import (
    ExecutionConfigV3Store, ExecutionResultV3Store,
    OrderPlanV3Store, PaperPortfolioStateV3Store,
)
from uq.execution.v5_stage_adapter import PaperV5StageAdapter
from uq.research_chain.resolver import FileResearchRunStore


ROOT = Path(__file__).resolve().parents[1]


def _stage(root, *, dataset_version="6.0.0"):
    config, paper_root, action_root, market_root, review_path, backtest_config = _environment(
        root, dataset_version=dataset_version,
    )
    action = config['corporate_action_binding']
    calendar = config['action_calendar_binding']
    market = PublishedPaperV5MarketData(
        MarketDatasetPublisher(market_root),
        window_start=date.fromisoformat(DAYS[0]),
        window_end=date.fromisoformat(DAYS[-1]),
        action_root=action_root,
        action_generation_id=action['dataset_generation_id'],
        action_checksum_sha256=action['data_checksum_sha256'],
        action_calendar_generation_id=calendar['dataset_generation_id'],
        action_calendar_checksum_sha256=calendar['data_checksum_sha256'],
        execution_facts_binding=config['execution_facts_binding'],
        tax_review_path=review_path,
    )
    template = {
        key: config[key] for key in (
            'market', 'lot_size', 'fee_policy', 'price_policy',
            'quantity_policy', 'initial_state', 'data_delay_policy',
            'data_delay_reason', 'serialization_profiles',
            'corporate_action_model', 'dividend_tax_review_binding',
            'dividend_tax_account_model',
        )
    }
    template['initial_state'] = {
        key: config['initial_state'][key]
        for key in ('cash', 'holdings', 'valuation_price_basis')
    }
    template.update({
        'template_version': '4.0.0', 'status': 'reviewed', 'mode': 'paper',
        'state_mode_policy': 'initial_then_continuation',
        'paper_window_start_date': DAYS[0], 'paper_window_end_date': DAYS[-1],
        'market_data_binding': market.bindings()['bars_daily_v2'],
        'calendar_binding': market.bindings()['trading_calendar_snapshot_v1'],
        'suspension_binding': market.bindings()['suspension_snapshot_v1'],
        'corporate_action_binding': market.v4_action_binding(),
        'action_calendar_binding': market.v4_action_calendar_binding(),
        'execution_facts_binding': market.v4_execution_facts_binding(),
        'risk_policy_binding': json.loads(
            (ROOT / 'config/schemas/fixtures/paper-execution/risk_decision-valid.json')
            .read_text(encoding='utf-8')
        )['risk_policy_binding'],
    })
    common = dict(action_root=action_root, market_root=market_root,
                  tax_review_path=review_path)
    adapter = PaperV5StageAdapter(
        template, market=market,
        config_store=ExecutionConfigV3Store(paper_root, **common),
        plan_store=OrderPlanV3Store(paper_root, **common),
        result_store=ExecutionResultV3Store(paper_root, **common),
        state_store=PaperPortfolioStateV3Store(paper_root, **common),
    )
    frames = {
        day: pd.DataFrame({
            'instrument': pd.Series([NAME], dtype='string'),
            'weight': pd.Series([0.5 if position < 2 else 0.], dtype='float64'),
        })
        for position, day in enumerate(DAYS[:-1])
    }
    portfolio = SimpleNamespace(
        definition_manifest={'generation_id': '1' * 64},
        target_weight_frames=frames,
        target_weight_manifests={
            day: _target_manifest(frame, day) for day, frame in frames.items()
        },
    )
    def quality_for(family):
        def resolve(generation, _content=None):
            return _review(family + '_v3', generation)
        return resolve

    qualities = {
        family: quality_for(family)
        for family in (
            'execution_config', 'order_plan', 'execution_result',
            'paper_portfolio_state',
        )
    }
    return adapter, portfolio, qualities, backtest_config, review_path


def _run(adapter, portfolio, qualities, root):
    (root / 'runs').mkdir(exist_ok=True)
    return adapter.run(
        _plan(), portfolio_stage_result=portfolio,
        decision_dates=DAYS[:-1], market=adapter.market,
        quality_decisions=qualities,
        run_store=FileResearchRunStore(root / 'runs'),
        risk_decision_source=_risk_source(),
        runner_identity={
            'code_fingerprint': 'e' * 64,
            'environment_profile': 'locked-test',
            'lock_digest_sha256': 'f' * 64,
        },
        created_at='2026-01-01T00:00:00+00:00',
    )


@pytest.mark.parametrize("dataset_version", ["6.0.0", "7.0.0"])
def test_v5_stage_publishes_continuous_tax_chain_and_retries(tmp_path, dataset_version):
    adapter, portfolio, qualities, _, _ = _stage(
        tmp_path, dataset_version=dataset_version,
    )
    result = _run(adapter, portfolio, qualities, tmp_path)
    assert len(result.bindings) == 20
    assert all('-v3/' in row['physical_path'] for row in result.bindings)
    sale_result, _ = adapter.result_store.read(result.bindings[10]['generation_id'])
    sale_state, _ = adapter.state_store.read(result.bindings[11]['generation_id'])
    debit_result, _ = adapter.result_store.read(result.bindings[14]['generation_id'])
    debit_state, _ = adapter.state_store.read(result.bindings[15]['generation_id'])
    assert sale_result['sale_day_tax_accrual_cny'] > 0
    assert sale_state['dividend_tax_payable_cny'] == sale_result['sale_day_tax_accrual_cny']
    assert debit_result['opening_tax_debit_cny'] == sale_state['dividend_tax_payable_cny']
    assert debit_state['dividend_tax_payable_cny'] == 0
    assert _run(adapter, portfolio, qualities, tmp_path).bindings == result.bindings


def test_v5_stage_rejects_wrong_review_before_publication(tmp_path):
    adapter, portfolio, qualities, _, _ = _stage(tmp_path)
    adapter.template['dividend_tax_review_binding']['review_sha256'] = 'f' * 64
    with pytest.raises(ContractError, match='issuer review differs'):
        _run(adapter, portfolio, qualities, tmp_path)
    assert not (tmp_path / 'paper' / 'execution-configs-v3').exists()
