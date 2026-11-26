"""Reviewed v3 paper stores re-read issuer tax and account ancestry."""
from __future__ import annotations

import copy
from datetime import date

import pandas as pd

import pytest

from tests.review_key import REVIEWER_PRIVATE_KEY
from tests.test_backtest_v4_corporate_action_engine import NAME
from tests.test_backtest_v5_domestic_individual_tax import DAYS, _v5_inputs
from tests.test_paper_execution_contracts import _reidentify_paper
from tests.test_paper_execution_phase4 import _risk
from tests.test_paper_execution_v2_stores import _facts, _market
from tests.test_paper_v3_tax_contracts import _v3
from uq.contracts.model_layer import (
    create_reviewed_quality_decision, initial_state_provenance_sha256,
)
from uq.errors import ContractError
from uq.execution.corporate_action_book import PaperCorporateActionBook
from uq.execution.stores import (
    ExecutionConfigStore, ExecutionConfigV3Store, OrderPlanV3Store,
    ExecutionResultV3Store, PaperPortfolioStateV3Store,
)
from uq.execution.v4_session import build_v4_order_plan, build_v4_paper_session
from uq.risk.publication import ConfigPublicationBinding


def _review(family: str, generation: str) -> dict:
    checks = {
        'execution_config_v3': [
            'schema_valid', 'event_calendar_facts_readback',
            'issuer_tax_review_readback', 'risk_decision_bound',
        ],
        'order_plan_v3': [
            'schema_valid', 'config_lineage_readback', 'action_binding_match',
            'tax_opening_replayed', 'payload_checksum',
        ],
        'execution_result_v3': [
            'schema_valid', 'plan_lineage_readback', 'action_binding_match',
            'tax_result_replayed', 'payload_checksum',
        ],
        'paper_portfolio_state_v3': [
            'schema_valid', 'result_lineage_readback',
            'action_book_snapshot_readback', 'tax_book_transition_replayed',
            'claims_nav_reconciled', 'payload_checksum',
        ],
    }[family]
    return create_reviewed_quality_decision(
        binding_type=family, policy='reject_all', status='passed',
        checks=[{'name': name, 'threshold': True, 'observed': True,
                 'level': 'error', 'result': 'passed'} for name in checks],
        errors=[], warnings=[], producer_code_fingerprint='a' * 64,
        private_key_pem=REVIEWER_PRIVATE_KEY,
        subject_generation_id=generation,
    )


def _environment(root, *, dataset_version="6.0.0"):
    action_root = root / 'actions'
    action_root.mkdir()
    paper_root = root / 'paper'
    paper_root.mkdir()
    market_root = root / 'market'
    v5, _prices, _facts_frame, _events, review_path = _v5_inputs(
        action_root, dataset_version=dataset_version,
    )
    market = _market(market_root, DAYS, instrument=NAME)
    config = _v3('execution_config')
    config['decision_date'], config['execution_date'] = DAYS[:2]
    config['initial_state']['cash'] = 10000.
    config['market_data_binding'] = market.bars_binding(date.fromisoformat(DAYS[0]))
    config['execution_market_binding'] = market.bars_binding(date.fromisoformat(DAYS[1]))
    config['calendar_binding'] = {
        **market.calendar_binding(date.fromisoformat(DAYS[1])),
        'family': 'trading_calendar_v1',
    }
    config['suspension_binding'] = market.suspension_binding(date.fromisoformat(DAYS[1]))
    config['corporate_action_binding'] = v5['corporate_action_binding']
    config['action_calendar_binding'] = {
        'dataset_type': 'calendar',
        'dataset_generation_id': v5['calendar_binding']['generation_id'],
        'data_checksum_sha256': v5['calendar_binding']['checksum_sha256'],
    }
    config['execution_facts_binding'] = _facts(action_root, DAYS, instrument=NAME)
    config['dividend_tax_review_binding'] = v5['dividend_tax_review_binding']
    config['initial_state']['provenance_sha256'] = initial_state_provenance_sha256(
        config['initial_state']
    )
    _reidentify_paper(config, 'execution_config')
    return config, paper_root, action_root, market_root, review_path, v5


def test_v3_config_store_requires_issuer_review_and_isolated_version(tmp_path):
    config, paper_root, action_root, market_root, review_path, _ = _environment(tmp_path)
    risk = _risk(config)
    store = ExecutionConfigV3Store(
        paper_root, action_root=action_root, market_root=market_root,
        tax_review_path=review_path,
    )
    with pytest.raises(ContractError, match='tax review document'):
        wrong = ExecutionConfigV3Store(
            paper_root, action_root=action_root, market_root=market_root,
            tax_review_path=review_path.parent / 'missing.json',
        )
        wrong._action_book(config)
    store.publish(
        config, quality_decision=_review('execution_config_v3', config['generation_id']),
        risk_decision=risk,
        config_publication=ConfigPublicationBinding(
            decision=risk, config_generation_id=config['generation_id'],
        ),
    )
    assert store.read(config['generation_id'])['dividend_tax_review_binding'] == (
        config['dividend_tax_review_binding']
    )
    with pytest.raises(ContractError):
        ExecutionConfigStore(paper_root).read(config['generation_id'])


def _book(config, action_root, review_path, *, state=None):
    action = config['corporate_action_binding']
    calendar = config['action_calendar_binding']
    return PaperCorporateActionBook.from_bound_panels(
        action_root,
        action_generation_id=action['dataset_generation_id'],
        action_checksum_sha256=action['data_checksum_sha256'],
        calendar_generation_id=calendar['dataset_generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
        start_date=DAYS[0], end_date=DAYS[-1],
        snapshot=state['action_book_snapshot'] if state is not None else None,
        tax_review_path=review_path,
    )


def _publish_session(config, risk, weight, paper_root, action_root, market_root,
                     review_path, *, prior=None):
    common = dict(action_root=action_root, market_root=market_root,
                  tax_review_path=review_path)
    config_store = ExecutionConfigV3Store(paper_root, **common)
    config_store.publish(
        config, quality_decision=_review('execution_config_v3', config['generation_id']),
        risk_decision=risk,
        config_publication=ConfigPublicationBinding(
            decision=risk, config_generation_id=config['generation_id'],
        ),
    )
    config = config_store.read(config['generation_id'])
    prior_frame = prior[1] if prior is not None else None
    prior_manifest = prior[0] if prior is not None else None
    target = pd.DataFrame({'instrument': [NAME], 'weight': [weight]})
    prices = {NAME: {'close': 10.}}
    execution = {NAME: {
        'open': 10., 'high': 10.5, 'low': 9.5, 'close': 10.,
        'volume': 100000., 'status': 'trading', 'limit_up': 11., 'limit_down': 9.,
    }}
    facts = {NAME: {
        'instrument': NAME, 'board': 'main', 'is_st': False,
        'suspended': False, 'has_price_limit': True,
        'limit_up': 11., 'limit_down': 9., 'limit_reference_price': 10.,
        'raw_previous_close': 10., 'buy_lot': 100, 'min_buy_shares': 100,
        'sell_lot': 1, 'industry': 'finance',
    }}
    plan, plan_frame = build_v4_order_plan(
        config, target, _book(config, action_root, review_path, state=prior_manifest),
        prices, previous_state_manifest=prior_manifest,
        previous_state_frame=prior_frame,
    )
    plan_store = OrderPlanV3Store(paper_root, **common)
    plan_store.publish(
        plan, plan_frame,
        quality_decision=lambda generation: _review('order_plan_v3', generation),
        risk_decision=risk,
    )
    plan, plan_frame = plan_store.read(plan['generation_id'])
    draft = build_v4_paper_session(
        config, plan, plan_frame, target,
        _book(config, action_root, review_path, state=prior_manifest),
        prices, execution, facts, suspended=set(),
        previous_state_manifest=prior_manifest,
        previous_state_frame=prior_frame,
    )
    result_store = ExecutionResultV3Store(paper_root, **common)
    result_store.publish(
        draft.result_manifest, draft.result_frame,
        quality_decision=lambda generation: _review('execution_result_v3', generation),
    )
    result, _ = result_store.read(draft.result_manifest['generation_id'])
    state_manifest = draft.state_manifest(result)
    state_store = PaperPortfolioStateV3Store(paper_root, **common)
    state_store.publish(
        state_manifest, draft.state_frame,
        quality_decision=lambda generation: _review('paper_portfolio_state_v3', generation),
    )
    return result, state_store.read(state_manifest['generation_id'])


def test_v3_paper_chain_accrues_sale_tax_then_debits_next_session(tmp_path):
    config, paper_root, action_root, market_root, review_path, _ = _environment(tmp_path)
    prior = None
    results = []
    states = []
    for position, weight in enumerate((0.5, 0.5, 0., 0.)):
        if position:
            config = copy.deepcopy(config)
            config['execution_id'] = f'v3-tax-session-{position}'
            config['state_mode'] = 'continuation'
            config['decision_date'], config['execution_date'] = DAYS[position:position + 2]
            config['initial_state'] = None
            config['input_state_binding'] = {
                'family': 'paper_portfolio_state_v3',
                'generation_id': prior[0]['generation_id'],
                'manifest_digest_sha256': prior[0]['manifest_digest_sha256'],
                'as_of_date': DAYS[position],
            }
            market = _market_reader(market_root)
            config['market_data_binding'] = market.bars_binding(
                date.fromisoformat(DAYS[position])
            )
            config['execution_market_binding'] = market.bars_binding(
                date.fromisoformat(DAYS[position + 1])
            )
            config['calendar_binding'] = {
                **market.calendar_binding(date.fromisoformat(DAYS[position + 1])),
                'family': 'trading_calendar_v1',
            }
            config['suspension_binding'] = market.suspension_binding(
                date.fromisoformat(DAYS[position + 1])
            )
            config['risk_decision_binding'] = None
            _reidentify_paper(config, 'execution_config')
        risk = _risk(config)
        result, prior = _publish_session(
            config, risk, weight, paper_root, action_root, market_root,
            review_path, prior=prior,
        )
        results.append(result)
        states.append(prior[0])
    assert states[0]['dividend_tax_payable_cny'] == 0.
    assert states[2]['dividend_tax_payable_cny'] > 0.
    assert results[2]['sale_day_tax_accrual_cny'] == states[2]['dividend_tax_payable_cny']
    assert results[3]['opening_tax_debit_cny'] == states[2]['dividend_tax_payable_cny']
    assert states[3]['dividend_tax_payable_cny'] == 0.
    forged = copy.deepcopy(states[3])
    forged['dividend_tax_ledger'] = []
    _reidentify_paper(forged, 'paper_portfolio_state')
    state_store = PaperPortfolioStateV3Store(
        paper_root, action_root=action_root, market_root=market_root,
        tax_review_path=review_path,
    )
    with pytest.raises(ContractError, match='tax state differs from replayed'):
        state_store.publish(
            forged, prior[1],
            quality_decision=lambda generation: _review(
                'paper_portfolio_state_v3', generation,
            ),
        )


def _market_reader(root):
    from uq.execution.market_dataset_publisher import MarketDatasetPublisher
    from uq.execution.market_source import PublishedPaperMarketData
    return PublishedPaperMarketData(
        MarketDatasetPublisher(root), window_start=date.fromisoformat(DAYS[0]),
        window_end=date.fromisoformat(DAYS[-1]),
    )
