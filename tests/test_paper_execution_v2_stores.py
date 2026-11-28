from __future__ import annotations

import copy
import hashlib
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from tests.review_key import REVIEWER_PRIVATE_KEY
from tests.test_paper_execution_contracts import _reidentify_paper, _v2_paper, _valid
from tests.test_paper_corporate_action_book import DAYS, EVENT_ID, _book, _panel
from tests.test_paper_execution_phase4 import _risk
from tests.test_paper_execution_phase2 import _decision_prices, _execution_market, _target
from uq.backtest.corporate_actions import (
    ACTION_EVENT_COLUMNS, dividend_coverage_row, rights_issue_coverage_row,
)
from uq.backtest.execution_facts import ExecutionFactsStore, facts_binding
from uq.contracts.gate_contracts import sha256_json
from uq.contracts.model_layer import create_reviewed_quality_decision
from uq.errors import ContractError
from uq.execution.corporate_action_book import PaperCorporateActionBook
from uq.execution.engine import PaperExecutionEngine
from uq.execution.market_dataset_publisher import MarketDatasetPublisher
from uq.execution.market_source import PublishedPaperMarketData
from uq.execution.planner import PaperOrderPlanner
from uq.execution.state import PaperPortfolioStateBuilder
from uq.execution.stores import (
    ExecutionConfigStore, ExecutionConfigV2Store, ExecutionResultV2Store,
    OrderPlanV2Store, PaperPortfolioStateStore, PaperPortfolioStateV2Store,
)
from uq.execution.v4_session import build_v4_order_plan, build_v4_paper_session
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore
from uq.risk.publication import ConfigPublicationBinding


def _review(family: str, generation_id: str) -> dict:
    checks = {
        'execution_config_v2': [
            'schema_valid', 'event_calendar_facts_readback', 'risk_decision_bound',
        ],
        'order_plan_v2': [
            'schema_valid', 'config_lineage_readback', 'action_binding_match',
            'payload_checksum',
        ],
        'execution_result_v2': [
            'schema_valid', 'plan_lineage_readback', 'action_binding_match',
            'payload_checksum',
        ],
        'paper_portfolio_state_v2': [
            'schema_valid', 'result_lineage_readback',
            'action_book_snapshot_readback', 'claims_nav_reconciled',
            'payload_checksum',
        ],
    }[family]
    return create_reviewed_quality_decision(
        binding_type=family, policy='reject_all', status='passed',
        checks=[{'name': name, 'threshold': True, 'observed': True,
                 'level': 'error', 'result': 'passed'} for name in checks],
        errors=[], warnings=[], producer_code_fingerprint='a' * 64,
        private_key_pem=REVIEWER_PRIVATE_KEY,
        subject_generation_id=generation_id,
    )


def _facts(root: Path, days: list[str], instrument: str = '000001.XSHE') -> dict:
    frame = pd.DataFrame([{
        'date': day, 'instrument': instrument,
        'visible_at': day + 'T01:00:00+00:00',
        'board': 'main', 'is_st': False, 'suspended': False,
        'has_price_limit': True, 'limit_up': 11.0, 'limit_down': 9.0,
        'limit_reference_price': 10.0, 'raw_previous_close': 10.0,
        'buy_lot': 100, 'min_buy_shares': 100, 'sell_lot': 1,
        'industry': 'finance',
    } for day in days])
    return facts_binding(ExecutionFactsStore(root).publish(
        frame, source_id='paper-v2-test', source_approval_ref='reviewed-test-facts',
    ))


def _actions(root: Path, dividend_event: dict | None = None,
             days: list[str] | None = None) -> tuple[dict, dict, dict]:
    store = BacktestMarketDatasetStore(root)
    days = days or ['2026-01-05', '2026-01-06']
    window = {'window_start': date.fromisoformat(days[0]),
              'window_end': date.fromisoformat(days[-1]),
              'sources': {'fixture': 'paper-v2-reviewed'}, 'producer': 'test'}
    calendar = store.publish(
        pd.DataFrame({'date': days, 'instrument': ['__calendar__'] * len(days)}),
        dataset_type='calendar', **window,
    )
    rows = ([dividend_event] if dividend_event is not None else []) + [
        rights_issue_coverage_row(start_date=days[0], end_date=days[-1],
                                  source_approval_ref='reviewed-test-rights'),
        dividend_coverage_row(start_date=days[0], end_date=days[-1],
                              source_approval_ref='reviewed-test-dividends'),
    ]
    panel = pd.DataFrame(rows, columns=ACTION_EVENT_COLUMNS)
    actions = store.publish(panel, dataset_type='corporate_action_events', **window)
    facts = _facts(root, days)
    return calendar, actions, facts


def _market(root: Path, days: list[str], instrument: str = '000001.XSHE') -> PublishedPaperMarketData:
    publisher = MarketDatasetPublisher(root)
    publisher.publish_calendar_snapshot(
        partition_date=date.fromisoformat(days[-1]),
        window_start=date.fromisoformat(days[0]),
        window_end=date.fromisoformat(days[-1]),
        sessions=[date.fromisoformat(day) for day in days],
        primary_source='paper-v2-test', independent_source='independent-test',
    )
    for day in days:
        publisher.publish_suspension_snapshot(
            partition_date=date.fromisoformat(day),
            window_start=date.fromisoformat(days[0]),
            window_end=date.fromisoformat(days[-1]),
            frame=pd.DataFrame({'instrument': pd.Series([], dtype='string')}),
        )
    source = root.parent / 'paper-v2-source-bars.parquet'
    for day in days:
        frame = pd.DataFrame([{
            'date': day, 'instrument': instrument,
            'open': 10.0, 'high': 10.5, 'low': 9.5, 'close': 10.0,
            'volume': 100000.0, 'status': 'trading',
            'limit_up': 11.0, 'limit_down': 9.0,
        }])
        frame.to_parquet(source, index=False)
        publisher.publish_bars_partition(
            partition_date=date.fromisoformat(day),
            window_start=date.fromisoformat(days[0]),
            window_end=date.fromisoformat(days[-1]),
            source_data_path=source, source_generation_id='a' * 64,
            source_data_checksum_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            columns=list(frame.columns), row_count=len(frame),
        )
    return PublishedPaperMarketData(
        publisher, window_start=date.fromisoformat(days[0]),
        window_end=date.fromisoformat(days[-1]),
    )


def _published_config(paper_root: Path, action_root: Path,
                      dividend_event: dict | None = None,
                      days: list[str] | None = None,
                      facts_days: list[str] | None = None) -> tuple[dict, dict, dict, dict]:
    paper_root.mkdir()
    days = days or ['2026-01-05', '2026-01-06']
    calendar, actions, facts = _actions(action_root, dividend_event, days)
    if facts_days is not None:
        facts = _facts(action_root, facts_days)
    market_root = paper_root.parent / 'market'
    market = _market(market_root, days)
    config = _v2_paper('execution_config')
    config['market_data_binding'] = market.bars_binding(date(2026, 1, 5))
    config['execution_market_binding'] = market.bars_binding(date(2026, 1, 6))
    config['calendar_binding'] = {
        **market.calendar_binding(date(2026, 1, 6)), 'family': 'trading_calendar_v1',
    }
    config['suspension_binding'] = market.suspension_binding(date(2026, 1, 6))
    config['corporate_action_binding'] = {
        'dataset_type': 'corporate_action_events',
        'dataset_generation_id': actions['generation_id'],
        'data_checksum_sha256': actions['data_checksum_sha256'],
    }
    config['action_calendar_binding'] = {
        'dataset_type': 'calendar',
        'dataset_generation_id': calendar['generation_id'],
        'data_checksum_sha256': calendar['data_checksum_sha256'],
    }
    config['execution_facts_binding'] = facts
    config = _reidentify_paper(config, 'execution_config')
    risk = _risk(config)
    store = ExecutionConfigV2Store(
        paper_root, action_root=action_root, market_root=market_root,
    )
    store.publish(
        config, quality_decision=_review('execution_config_v2', config['generation_id']),
        risk_decision=risk,
        config_publication=ConfigPublicationBinding(
            decision=risk, config_generation_id=config['generation_id'],
        ),
    )
    return store.read(config['generation_id']), risk, calendar, actions


def test_v2_config_store_publishes_only_with_signed_review_and_live_action_readback(
    tmp_path: Path,
) -> None:
    paper_root, action_root = tmp_path / 'paper', tmp_path / 'actions'
    config, risk, calendar, actions = _published_config(paper_root, action_root)
    store = ExecutionConfigV2Store(
        paper_root, action_root=action_root, market_root=tmp_path / 'market',
    )
    assert store.read(config['generation_id']) == config
    with pytest.raises(ContractError):
        ExecutionConfigStore(paper_root).read(config['generation_id'])
    unreviewed = copy.deepcopy(config)
    unreviewed['execution_id'] = 'unreviewed-v2'
    unreviewed = _reidentify_paper(unreviewed, 'execution_config')
    unreviewed_risk = _risk(unreviewed)
    with pytest.raises(ContractError, match='external quality decision'):
        store.publish(
            unreviewed, quality_decision={}, risk_decision=unreviewed_risk,
            config_publication=ConfigPublicationBinding(
                decision=unreviewed_risk,
                config_generation_id=unreviewed['generation_id'],
            ),
        )
    assert not store._partition_path(unreviewed).exists()
    stale = copy.deepcopy(config)
    stale['action_calendar_binding']['data_checksum_sha256'] = 'f' * 64
    stale = _reidentify_paper(stale, 'execution_config')
    with pytest.raises(ContractError, match='checksum'):
        store.publish(
            stale, quality_decision={}, risk_decision=risk, config_publication=None,
        )
    wrong_facts = copy.deepcopy(config)
    wrong_facts['execution_facts_binding']['data_checksum_sha256'] = 'f' * 64
    wrong_facts = _reidentify_paper(wrong_facts, 'execution_config')
    with pytest.raises(ContractError, match='facts binding mismatch'):
        store.publish(
            wrong_facts, quality_decision={}, risk_decision=risk,
            config_publication=None,
        )
    wrong_market = copy.deepcopy(config)
    wrong_market['execution_market_binding']['generation_id'] = 'f' * 64
    wrong_market = _reidentify_paper(wrong_market, 'execution_config')
    with pytest.raises(ContractError, match='owning market partition'):
        store.publish(
            wrong_market, quality_decision={}, risk_decision=risk,
            config_publication=None,
        )
    incomplete_market = copy.deepcopy(config)
    incomplete_market['execution_market_binding']['required_columns'] = ['open']
    incomplete_market = _reidentify_paper(incomplete_market, 'execution_config')
    with pytest.raises(ContractError, match='complete paper bar columns'):
        store.publish(
            incomplete_market, quality_decision={}, risk_decision=risk,
            config_publication=None,
        )
    wrong_calendar = copy.deepcopy(config)
    wrong_calendar['calendar_binding']['generation_id'] = 'f' * 64
    wrong_calendar = _reidentify_paper(wrong_calendar, 'execution_config')
    with pytest.raises(ContractError, match='calendar binding differs'):
        store.publish(
            wrong_calendar, quality_decision={}, risk_decision=risk,
            config_publication=None,
        )
    wrong_suspension = copy.deepcopy(config)
    wrong_suspension['suspension_binding']['generation_id'] = 'f' * 64
    wrong_suspension = _reidentify_paper(wrong_suspension, 'execution_config')
    with pytest.raises(ContractError, match='suspension binding differs'):
        store.publish(
            wrong_suspension, quality_decision={}, risk_decision=risk,
            config_publication=None,
        )
    market_data = tmp_path / 'market' / 'bars_daily_v2' / '2026-01-06' / 'data.parquet'
    original_market = market_data.read_bytes()
    market_data.write_bytes(original_market + b'bad')
    with pytest.raises(ContractError, match='tampered bars_daily_v2 partition'):
        store.read(config['generation_id'])
    market_data.write_bytes(original_market)
    suspension_data = tmp_path / 'market' / 'suspension_snapshot_v1' / '2026-01-06' / 'data.parquet'
    original_suspension = suspension_data.read_bytes()
    suspension_data.write_bytes(original_suspension + b'bad')
    with pytest.raises(ContractError, match='tampered suspension_snapshot_v1 partition'):
        store.read(config['generation_id'])
    suspension_data.write_bytes(original_suspension)
    action_data = action_root / 'backtest_market_data' / f"dataset={actions['generation_id']}" / 'data.parquet'
    original_action = action_data.read_bytes()
    action_data.write_bytes(original_action + b'bad')
    with pytest.raises(ContractError, match='checksum'):
        store.read(config['generation_id'])
    action_data.write_bytes(original_action)
    fact_data = action_root / 'backtest_execution_facts' / f"generation={config['execution_facts_binding']['generation_id']}" / 'data.parquet'
    fact_data.write_bytes(fact_data.read_bytes() + b'bad')
    with pytest.raises(ContractError, match='checksum'):
        store.read(config['generation_id'])


def test_v2_config_accepts_facts_covering_a_broader_window(tmp_path: Path) -> None:
    paper_root, action_root = tmp_path / 'paper', tmp_path / 'actions'
    days = ['2026-01-05', '2026-01-06']
    config, _, _, _ = _published_config(
        paper_root, action_root, days=days,
        facts_days=[*days, '2026-01-07'],
    )
    facts_manifest, _ = ExecutionFactsStore(action_root).read(
        config['execution_facts_binding']['generation_id']
    )
    assert facts_manifest['window_start'] == days[0]
    assert facts_manifest['window_end'] == '2026-01-07'


def test_v2_config_rejects_facts_that_omit_a_governed_session(tmp_path: Path) -> None:
    paper_root, action_root = tmp_path / 'paper', tmp_path / 'actions'
    with pytest.raises(ContractError, match='omit governed sessions'):
        _published_config(
            paper_root, action_root,
            facts_days=['2026-01-05', '2026-01-07'],
        )


def _published_plan(tmp_path: Path, dividend_event: dict | None = None,
                    days: list[str] | None = None) -> tuple[dict, dict, dict, pd.DataFrame, Path, Path]:
    paper_root, action_root = tmp_path / 'paper', tmp_path / 'actions'
    config, risk, _, _ = _published_config(paper_root, action_root, dividend_event, days)
    action = config['corporate_action_binding']
    calendar = config['action_calendar_binding']
    book = PaperCorporateActionBook.from_bound_panels(
        action_root,
        action_generation_id=action['dataset_generation_id'],
        action_checksum_sha256=action['data_checksum_sha256'],
        calendar_generation_id=calendar['dataset_generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
        start_date=(days or ['2026-01-05', '2026-01-06'])[0],
        end_date=(days or ['2026-01-05', '2026-01-06'])[-1],
    )
    plan, frame = build_v4_order_plan(config, _target(), book, _decision_prices())
    store = OrderPlanV2Store(
        paper_root, action_root=action_root, market_root=paper_root.parent / 'market',
    )
    store.publish(
        plan, frame, quality_decision=lambda generation: _review('order_plan_v2', generation),
        risk_decision=risk,
    )
    published, reread = store.read(plan['generation_id'])
    assert published == plan
    pd.testing.assert_frame_equal(reread, frame)
    return config, risk, plan, frame, paper_root, action_root


def test_v2_plan_store_binds_published_config_and_action_calendar(tmp_path: Path) -> None:
    _, risk, plan, frame, paper_root, action_root = _published_plan(tmp_path)
    store = OrderPlanV2Store(
        paper_root, action_root=action_root, market_root=tmp_path / 'market',
    )
    wrong = copy.deepcopy(plan)
    wrong['action_calendar_binding']['data_checksum_sha256'] = 'f' * 64
    wrong = _reidentify_paper(wrong, 'order_plan')
    with pytest.raises(ContractError, match='action_calendar_binding differs'):
        store.publish(wrong, frame, quality_decision={}, risk_decision=risk)
    wrong_fingerprint = copy.deepcopy(plan)
    wrong_fingerprint['logical_fingerprint'] = 'f' * 64
    wrong_fingerprint = _reidentify_paper(wrong_fingerprint, 'order_plan')
    with pytest.raises(ContractError, match='logical fingerprint'):
        store.publish(wrong_fingerprint, frame, quality_decision={}, risk_decision=risk)
    wrong_market = copy.deepcopy(plan)
    wrong_market['execution_market_binding']['generation_id'] = 'f' * 64
    wrong_market = _reidentify_paper(wrong_market, 'order_plan')
    with pytest.raises(ContractError, match='execution market binding differs'):
        store.publish(wrong_market, frame, quality_decision={}, risk_decision=risk)


def test_v4_session_builder_publishes_real_v2_result_and_state(tmp_path: Path) -> None:
    config, _, plan, plan_frame, paper_root, action_root = _published_plan(tmp_path)
    action = config['corporate_action_binding']
    calendar = config['action_calendar_binding']
    book = PaperCorporateActionBook.from_bound_panels(
        action_root,
        action_generation_id=action['dataset_generation_id'],
        action_checksum_sha256=action['data_checksum_sha256'],
        calendar_generation_id=calendar['dataset_generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
        start_date=config['decision_date'], end_date=config['execution_date'],
    )
    draft = build_v4_paper_session(
        config, plan, plan_frame, _target(), book,
        _decision_prices(), _execution_market(), {}, suspended=set(),
    )
    result_store = ExecutionResultV2Store(
        paper_root, action_root=action_root, market_root=tmp_path / 'market',
    )
    result_store.publish(
        draft.result_manifest, draft.result_frame,
        quality_decision=lambda generation: _review('execution_result_v2', generation),
    )
    published_result, result_frame = result_store.read(
        draft.result_manifest['generation_id']
    )
    pd.testing.assert_frame_equal(result_frame, draft.result_frame)
    state_manifest = draft.state_manifest(published_result)
    state_store = PaperPortfolioStateV2Store(
        paper_root, action_root=action_root, market_root=tmp_path / 'market',
    )
    state_store.publish(
        state_manifest, draft.state_frame,
        quality_decision=lambda generation: _review('paper_portfolio_state_v2', generation),
    )
    published_state, state_frame = state_store.read(state_manifest['generation_id'])
    pd.testing.assert_frame_equal(state_frame, draft.state_frame)
    assert published_state['action_book_snapshot'] == book.snapshot()
    assert published_state['cash'] == published_result['closing_cash']
    assert published_state['portfolio_value_cny'] == published_result['closing_portfolio_value']
    assert state_frame.loc[0, 'quantity'] == 5500
    assert state_frame.loc[0, 'buy_locked_quantity'] == 4500
    assert state_frame.loc[0, 'average_cost'] > 10.0


def test_v4_session_builder_pays_cash_and_lists_t1_locked_shares(tmp_path: Path) -> None:
    decision_day, execution_day = '2026-01-05', '2026-01-06'
    event = _panel().loc[lambda rows: rows['event_type'] == 'dividend'].iloc[0].to_dict()
    event.update({
        'instrument': '000001.XSHE', 'record_date': decision_day,
        'ex_date': execution_day, 'pay_date': execution_day,
        'div_listdate': execution_day,
        'source_announcement_date': decision_day,
        'implementation_announcement_date': decision_day,
    })
    config, _, plan, plan_frame, paper_root, action_root = _published_plan(tmp_path, event)
    action = config['corporate_action_binding']
    calendar = config['action_calendar_binding']
    book = PaperCorporateActionBook.from_bound_panels(
        action_root,
        action_generation_id=action['dataset_generation_id'],
        action_checksum_sha256=action['data_checksum_sha256'],
        calendar_generation_id=calendar['dataset_generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
        start_date=decision_day, end_date=execution_day,
    )
    draft = build_v4_paper_session(
        config, plan, plan_frame, _target(), book,
        _decision_prices(), _execution_market(), {}, suspended=set(),
    )
    assert draft.result_manifest['opening_cash'] == 100500.0
    assert plan_frame.loc[0, 'previous_quantity'] == 1100
    assert draft.state_frame.loc[0, 'quantity'] == 5500
    assert draft.state_frame.loc[0, 'buy_locked_quantity'] == 4500
    assert [item['event'] for item in draft.action_ledger] == [
        'ex_date_receivable', 'cash_paid', 'shares_listed_t1_locked',
    ]
    result_store = ExecutionResultV2Store(
        paper_root, action_root=action_root, market_root=tmp_path / 'market',
    )
    result_store.publish(
        draft.result_manifest, draft.result_frame,
        quality_decision=lambda generation: _review('execution_result_v2', generation),
    )
    result, _ = result_store.read(draft.result_manifest['generation_id'])
    state_manifest = draft.state_manifest(result)
    state_store = PaperPortfolioStateV2Store(
        paper_root, action_root=action_root, market_root=tmp_path / 'market',
    )
    state_store.publish(
        state_manifest, draft.state_frame,
        quality_decision=lambda generation: _review('paper_portfolio_state_v2', generation),
    )
    state, frame = state_store.read(state_manifest['generation_id'])
    assert state['action_book_snapshot']['record_shares'][event['event_id']] == 1000
    assert state['cash_receivable_cny'] == 0.0
    assert state['stock_receivable_shares'] == 0
    assert state['portfolio_value_cny'] == state['cash'] + frame['market_value'].sum()


def test_v4_planner_uses_settled_cash_and_preserves_listing_day_lock(tmp_path: Path) -> None:
    event = _panel().loc[lambda rows: rows['event_type'] == 'dividend'].iloc[0].to_dict()
    event.update({
        'instrument': '000001.XSHE', 'record_date': '2026-01-05',
        'ex_date': '2026-01-06', 'pay_date': '2026-01-06',
        'div_listdate': '2026-01-06',
        'source_announcement_date': '2026-01-05',
        'implementation_announcement_date': '2026-01-05',
    })
    config, _, _, _ = _published_config(tmp_path / 'paper', tmp_path / 'actions', event)
    action = config['corporate_action_binding']
    calendar = config['action_calendar_binding']
    book = PaperCorporateActionBook.from_bound_panels(
        tmp_path / 'actions',
        action_generation_id=action['dataset_generation_id'],
        action_checksum_sha256=action['data_checksum_sha256'],
        calendar_generation_id=calendar['dataset_generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
        start_date='2026-01-05', end_date='2026-01-06',
    )
    initial = config['initial_state']
    book.open_session('2026-01-05')
    book.close_session('2026-01-05', {'000001.XSHE': 1000})
    opening = book.open_portfolio_session(
        '2026-01-06', initial['holdings'], initial['cash'],
    )
    plan, _ = PaperOrderPlanner().plan(
        config, _target(), None, _decision_prices(),
        opening_cash=opening['available_cash_cny'],
        settled_holdings=opening['holdings'],
    )
    with pytest.raises(ContractError, match='requires action-settled holdings'):
        PaperOrderPlanner().plan(
            config, _target(), None, _decision_prices(),
            opening_cash=config['initial_state']['cash'],
        )
    assert opening['available_cash_cny'] == 100500.0
    assert plan.loc[0, 'previous_quantity'] == 1100
    assert plan.loc[0, 'sellable_quantity'] == 1000
    sell_plan, _ = PaperOrderPlanner().plan(
        config,
        pd.DataFrame({'instrument': ['000001.XSHE'], 'weight': [0.0]}),
        None, _decision_prices(), opening_cash=opening['available_cash_cny'],
        settled_holdings=opening['holdings'],
    )
    assert sell_plan.loc[0, 'side'] == 'sell'
    assert sell_plan.loc[0, 'requested_quantity'] == 1000
    wrong_lock = copy.deepcopy(opening['holdings'])
    wrong_lock[0]['sellable_quantity'] = 1100
    with pytest.raises(ContractError, match='sellable quantity does not reconcile'):
        PaperOrderPlanner().plan(
            config, _target(), None, _decision_prices(),
            opening_cash=opening['available_cash_cny'],
            settled_holdings=wrong_lock,
        )
    with pytest.raises(ContractError, match='require the v2 contract'):
        PaperOrderPlanner().plan(
            _valid('execution_config'), _target(), None, _decision_prices(),
            opening_cash=100000.0, settled_holdings=opening['holdings'],
        )


def test_v4_session_continues_through_receivable_payment_and_listing(tmp_path: Path) -> None:
    days = ['2026-01-05', '2026-01-06', '2026-01-07']
    event = _panel().loc[lambda rows: rows['event_type'] == 'dividend'].iloc[0].to_dict()
    event.update({
        'instrument': '000001.XSHE', 'record_date': days[0],
        'ex_date': days[1], 'pay_date': days[2], 'div_listdate': days[2],
        'source_announcement_date': days[0],
        'implementation_announcement_date': days[0],
    })
    config1, _, plan1, plan_frame1, paper_root, action_root = _published_plan(
        tmp_path, event, days,
    )
    market_root = tmp_path / 'market'
    action = config1['corporate_action_binding']
    calendar = config1['action_calendar_binding']

    def action_book(snapshot: dict | None = None) -> PaperCorporateActionBook:
        return PaperCorporateActionBook.from_bound_panels(
            action_root,
            action_generation_id=action['dataset_generation_id'],
            action_checksum_sha256=action['data_checksum_sha256'],
            calendar_generation_id=calendar['dataset_generation_id'],
            calendar_checksum_sha256=calendar['data_checksum_sha256'],
            start_date=days[0], end_date=days[-1], snapshot=snapshot,
        )

    result_store = ExecutionResultV2Store(
        paper_root, action_root=action_root, market_root=market_root,
    )
    state_store = PaperPortfolioStateV2Store(
        paper_root, action_root=action_root, market_root=market_root,
    )
    draft1 = build_v4_paper_session(
        config1, plan1, plan_frame1, _target(), action_book(),
        _decision_prices(), _execution_market(), {}, suspended=set(),
    )
    result_store.publish(
        draft1.result_manifest, draft1.result_frame,
        quality_decision=lambda generation: _review('execution_result_v2', generation),
    )
    result1, _ = result_store.read(draft1.result_manifest['generation_id'])
    state_manifest1 = draft1.state_manifest(result1)
    state_store.publish(
        state_manifest1, draft1.state_frame,
        quality_decision=lambda generation: _review('paper_portfolio_state_v2', generation),
    )
    state1, state_frame1 = state_store.read(state_manifest1['generation_id'])
    assert state1['cash_receivable_cny'] == 500.0
    assert state1['stock_receivable_shares'] == 100

    market = PublishedPaperMarketData(
        MarketDatasetPublisher(market_root),
        window_start=date.fromisoformat(days[0]),
        window_end=date.fromisoformat(days[-1]),
    )
    config2 = copy.deepcopy(config1)
    config2.update({
        'execution_id': 'continuation-v2-test',
        'state_mode': 'continuation',
        'decision_date': days[1], 'execution_date': days[2],
        'initial_state': None,
        'input_state_binding': {
            'family': 'paper_portfolio_state_v2',
            'generation_id': state1['generation_id'],
            'manifest_digest_sha256': state1['manifest_digest_sha256'],
            'as_of_date': days[1],
        },
        'market_data_binding': market.bars_binding(date.fromisoformat(days[1])),
        'execution_market_binding': market.bars_binding(date.fromisoformat(days[2])),
        'calendar_binding': {
            **market.calendar_binding(date.fromisoformat(days[2])),
            'family': 'trading_calendar_v1',
        },
        'suspension_binding': market.suspension_binding(date.fromisoformat(days[2])),
        'risk_decision_binding': None,
    })
    config2 = _reidentify_paper(config2, 'execution_config')
    risk2 = _risk(config2)
    config_store = ExecutionConfigV2Store(
        paper_root, action_root=action_root, market_root=market_root,
    )
    config_store.publish(
        config2, quality_decision=_review('execution_config_v2', config2['generation_id']),
        risk_decision=risk2,
        config_publication=ConfigPublicationBinding(
            decision=risk2, config_generation_id=config2['generation_id'],
        ),
    )
    config2 = config_store.read(config2['generation_id'])
    prior_holdings = state_frame1.to_dict(orient='records')
    preview = action_book(state1['action_book_snapshot']).open_portfolio_session(
        days[2], prior_holdings, state1['cash'],
    )
    assert preview['available_cash_cny'] == state1['cash'] + 500.0
    assert preview['holdings'][0]['buy_locked_quantity'] == 100
    plan2, plan_frame2 = build_v4_order_plan(
        config2, _target(), action_book(state1['action_book_snapshot']),
        _decision_prices(), previous_state_manifest=state1,
        previous_state_frame=state_frame1,
    )
    plan_store = OrderPlanV2Store(
        paper_root, action_root=action_root, market_root=market_root,
    )
    plan_store.publish(
        plan2, plan_frame2,
        quality_decision=lambda generation: _review('order_plan_v2', generation),
        risk_decision=risk2,
    )
    plan2, plan_frame2 = plan_store.read(plan2['generation_id'])
    draft2 = build_v4_paper_session(
        config2, plan2, plan_frame2, _target(),
        action_book(state1['action_book_snapshot']),
        _decision_prices(), _execution_market(), {}, suspended=set(),
        previous_state_manifest=state1, previous_state_frame=state_frame1,
    )
    result_store.publish(
        draft2.result_manifest, draft2.result_frame,
        quality_decision=lambda generation: _review('execution_result_v2', generation),
    )
    result2, _ = result_store.read(draft2.result_manifest['generation_id'])
    assert result2['opening_cash'] == state1['cash'] + 500.0
    state_manifest2 = draft2.state_manifest(result2)
    state_store.publish(
        state_manifest2, draft2.state_frame,
        quality_decision=lambda generation: _review('paper_portfolio_state_v2', generation),
    )
    state2, state_frame2 = state_store.read(state_manifest2['generation_id'])
    assert state2['cash_receivable_cny'] == 0.0
    assert state2['stock_receivable_shares'] == 0
    assert state_frame2.loc[0, 'buy_locked_quantity'] == 100
    assert state2['portfolio_value_cny'] == result2['closing_portfolio_value']


def test_v2_result_and_state_stores_read_back_parent_and_claims(tmp_path: Path) -> None:
    config, _, plan, plan_frame, paper_root, action_root = _published_plan(tmp_path)
    engine = PaperExecutionEngine()
    result_frame = pd.DataFrame(
        engine._execute_orders(
            config, plan_frame, _execution_market(), set(), set(),
            config['initial_state']['cash'],
        ), columns=engine.COLUMNS,
    ).astype(engine.DTYPES)
    aggregate = engine._aggregate_reconciliation(
        config, _target(), plan_frame, result_frame, 110000.0,
        config['initial_state']['holdings'],
    )
    closing_cash = config['initial_state']['cash'] + aggregate['net_cash_movement']
    result = _v2_paper('execution_result')
    result.update({
        'execution_id': config['execution_id'], 'state_mode': config['state_mode'],
        'decision_date': config['decision_date'], 'execution_date': config['execution_date'],
        'order_plan_generation_id': plan['generation_id'],
        'target_weights_binding': plan['target_weights_binding'],
        'input_state_binding': plan['input_state_binding'],
        'initial_state_provenance_sha256': plan['initial_state_provenance_sha256'],
        'market_data_binding': plan['market_data_binding'],
        'execution_market_binding': plan['execution_market_binding'],
        'calendar_binding': plan['calendar_binding'],
        'suspension_binding': plan['suspension_binding'],
        'corporate_action_binding': plan['corporate_action_binding'],
        'action_calendar_binding': plan['action_calendar_binding'],
        'execution_facts_binding': plan['execution_facts_binding'],
        'corporate_action_model': plan['corporate_action_model'],
        'risk_decision_binding': plan['risk_decision_binding'],
        'aggregate_reconciliation': aggregate,
        'opening_cash': config['initial_state']['cash'],
        'closing_cash': closing_cash,
        'opening_portfolio_value': 110000.0,
        'closing_portfolio_value': closing_cash + 55000.0,
        'row_count': len(result_frame),
        'columns': engine.COLUMNS, 'dtypes': engine.DTYPES,
        'logical_fingerprint': sha256_json(engine._canonical_records(result_frame)),
    })
    result = _reidentify_paper(result, 'execution_result')
    result_store = ExecutionResultV2Store(
        paper_root, action_root=action_root, market_root=tmp_path / 'market',
    )
    result_store.publish(
        result, result_frame,
        quality_decision=lambda generation: _review('execution_result_v2', generation),
    )
    reread_result, reread_frame = result_store.read(result['generation_id'])
    assert reread_result == result
    pd.testing.assert_frame_equal(reread_frame, result_frame)
    wrong_result = copy.deepcopy(result)
    wrong_result['aggregate_reconciliation']['total_fee_amount'] += 1.0
    wrong_result = _reidentify_paper(wrong_result, 'execution_result')
    with pytest.raises(ContractError, match='aggregate does not reconcile'):
        result_store.publish(wrong_result, result_frame, quality_decision={})

    forged_fill = result_frame.copy()
    filled = int(forged_fill.loc[0, 'filled_quantity'])
    forged_price = 9.9
    forged_gross = filled * forged_price
    forged_fee = engine._event_fee(config, 'buy', forged_gross)
    forged_net = -(forged_gross + forged_fee)
    forged_fill.loc[0, ['price', 'gross_amount', 'fee_amount', 'net_amount']] = [
        forged_price, forged_gross, forged_fee, forged_net,
    ]
    forged_result = copy.deepcopy(result)
    forged_result['aggregate_reconciliation'].update({
        'filled_buy_gross_amount': forged_gross,
        'total_fee_amount': forged_fee,
        'net_cash_movement': forged_net,
    })
    forged_result['closing_cash'] = forged_result['opening_cash'] + forged_net
    forged_result['closing_portfolio_value'] = forged_result['closing_cash'] + 55000.0
    forged_result['logical_fingerprint'] = sha256_json(
        engine._canonical_records(forged_fill)
    )
    forged_result = _reidentify_paper(forged_result, 'execution_result')
    with pytest.raises(ContractError, match='bound market replay'):
        result_store.publish(
            forged_result, forged_fill,
            quality_decision=lambda generation: _review('execution_result_v2', generation),
        )
    forged_opening = copy.deepcopy(result)
    forged_opening['opening_cash'] += 5.0
    forged_opening['closing_cash'] += 5.0
    forged_opening['closing_portfolio_value'] += 5.0
    forged_opening = _reidentify_paper(forged_opening, 'execution_result')
    with pytest.raises(ContractError, match='opening cash differs from action settlement'):
        result_store.publish(
            forged_opening, result_frame,
            quality_decision=lambda generation: _review('execution_result_v2', generation),
        )

    action = config['corporate_action_binding']
    calendar = config['action_calendar_binding']
    book = PaperCorporateActionBook.from_bound_panels(
        action_root,
        action_generation_id=action['dataset_generation_id'],
        action_checksum_sha256=action['data_checksum_sha256'],
        calendar_generation_id=calendar['dataset_generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
        start_date=config['decision_date'], end_date=config['execution_date'],
    )
    book.open_session(config['decision_date'])
    book.close_session(config['decision_date'], {'000001.XSHE': 1000})
    book.open_session(config['execution_date'])
    book.close_session(config['execution_date'], {'000001.XSHE': 5500})
    state_frame = pd.DataFrame([{
        'instrument': '000001.XSHE', 'quantity': 5500,
        'average_cost': (1000 * 10.0 + 4500 * 10.0 + 11.7) / 5500,
        'buy_locked_quantity': 4500, 'sellable_quantity': 1000,
        'market_value': 55000.0,
    }]).astype({
        'instrument': 'string', 'quantity': 'int64', 'average_cost': 'float64',
        'buy_locked_quantity': 'int64', 'sellable_quantity': 'int64',
        'market_value': 'float64',
    })
    state = _v2_paper('paper_portfolio_state')
    state.update({
        'state_mode': 'initial', 'previous_state_binding': None,
        'execution_id': config['execution_id'], 'state_date': config['execution_date'],
        'execution_result_binding': {
            'family': 'execution_result_v2',
            'generation_id': result['generation_id'],
            'manifest_digest_sha256': result['manifest_digest_sha256'],
        },
        'target_weights_binding': result['target_weights_binding'],
        'risk_decision_binding': result['risk_decision_binding'],
        'market_data_binding': result['market_data_binding'],
        'execution_market_binding': result['execution_market_binding'],
        'corporate_action_binding': result['corporate_action_binding'],
        'action_calendar_binding': result['action_calendar_binding'],
        'execution_facts_binding': result['execution_facts_binding'],
        'corporate_action_model': result['corporate_action_model'],
        'action_book_snapshot': book.snapshot(),
        'corporate_action_ledger': [],
        'cash': closing_cash, 'cash_receivable_cny': 0.0,
        'stock_receivable_shares': 0, 'stock_receivable_value_cny': 0.0,
        'valuation_prices': [{'instrument': '000001.XSHE', 'price': 10.0}],
        'holdings_value_cny': 55000.0,
        'portfolio_value_cny': closing_cash + 55000.0,
        'row_count': len(state_frame),
        'logical_fingerprint': sha256_json(state_frame.to_dict(orient='records')),
    })
    state = _reidentify_paper(state, 'paper_portfolio_state')
    state_store = PaperPortfolioStateV2Store(
        paper_root, action_root=action_root, market_root=tmp_path / 'market',
    )
    state_store.publish(
        state, state_frame,
        quality_decision=lambda generation: _review('paper_portfolio_state_v2', generation),
    )
    reread_state, reread_holdings = state_store.read(state['generation_id'])
    assert reread_state == state
    pd.testing.assert_frame_equal(reread_holdings, state_frame)
    forged_source_price = copy.deepcopy(state)
    forged_source_price['valuation_prices'][0]['price'] = 10.1
    with pytest.raises(ContractError, match='bound market and facts'):
        state_store._validate_source_valuation(
            forged_source_price, state_frame, state_store._validate_state_actions(state),
        )
    bound_market_data = tmp_path / 'market' / 'bars_daily_v2' / '2026-01-06' / 'data.parquet'
    original_market_data = bound_market_data.read_bytes()
    bound_market_data.write_bytes(original_market_data + b'bad')
    with pytest.raises(ContractError, match='tampered bars_daily_v2 partition'):
        state_store.read(state['generation_id'])
    bound_market_data.write_bytes(original_market_data)
    wrong_state = copy.deepcopy(state)
    wrong_state['holdings_value_cny'] += 1.0
    wrong_state['portfolio_value_cny'] += 1.0
    wrong_state = _reidentify_paper(wrong_state, 'paper_portfolio_state')
    with pytest.raises(ContractError, match='cash or NAV differs'):
        state_store.publish(wrong_state, state_frame, quality_decision={})
    wrong_cash = copy.deepcopy(state)
    wrong_cash['cash'] += 1.0
    wrong_cash['portfolio_value_cny'] += 1.0
    wrong_cash = _reidentify_paper(wrong_cash, 'paper_portfolio_state')
    with pytest.raises(ContractError, match='cash or NAV differs'):
        state_store.publish(wrong_cash, state_frame, quality_decision={})
    wrong_holdings = state_frame.copy()
    wrong_holdings.loc[0, 'market_value'] += 1.0
    wrong_holdings_manifest = copy.deepcopy(state)
    wrong_holdings_manifest['logical_fingerprint'] = sha256_json(
        wrong_holdings.to_dict(orient='records')
    )
    wrong_holdings_manifest = _reidentify_paper(
        wrong_holdings_manifest, 'paper_portfolio_state'
    )
    with pytest.raises(ContractError, match='holdings value does not reconcile'):
        state_store.publish(wrong_holdings_manifest, wrong_holdings, quality_decision={})
    wrong_price = copy.deepcopy(state)
    wrong_price['valuation_prices'][0]['price'] = 10.1
    wrong_price = _reidentify_paper(wrong_price, 'paper_portfolio_state')
    with pytest.raises(ContractError, match='differs from valuation price'):
        state_store.publish(wrong_price, state_frame, quality_decision={})
    missing_price = copy.deepcopy(state)
    missing_price['valuation_prices'] = []
    missing_price = _reidentify_paper(missing_price, 'paper_portfolio_state')
    with pytest.raises(ContractError, match='omit or add'):
        state_store.publish(missing_price, state_frame, quality_decision={})
    wrong_holdings.loc[0, 'market_value'] = float('nan')
    with pytest.raises(ContractError, match='non-finite numeric values'):
        state_store.publish(copy.deepcopy(state), wrong_holdings, quality_decision={})

    forged_cost = state_frame.copy()
    forged_cost.loc[0, 'average_cost'] = 9.0
    forged_cost_manifest = copy.deepcopy(state)
    forged_cost_manifest['logical_fingerprint'] = sha256_json(
        forged_cost.to_dict(orient='records')
    )
    forged_cost_manifest = _reidentify_paper(
        forged_cost_manifest, 'paper_portfolio_state'
    )
    with pytest.raises(ContractError, match='transition holdings'):
        state_store.publish(
            forged_cost_manifest, forged_cost,
            quality_decision=lambda generation: _review('paper_portfolio_state_v2', generation),
        )

    forged_lock = state_frame.copy()
    forged_lock.loc[0, 'buy_locked_quantity'] = 0
    forged_lock.loc[0, 'sellable_quantity'] = 5500
    forged_lock_manifest = copy.deepcopy(state)
    forged_lock_manifest['logical_fingerprint'] = sha256_json(
        forged_lock.to_dict(orient='records')
    )
    forged_lock_manifest = _reidentify_paper(
        forged_lock_manifest, 'paper_portfolio_state'
    )
    with pytest.raises(ContractError, match='transition holdings'):
        state_store.publish(
            forged_lock_manifest, forged_lock,
            quality_decision=lambda generation: _review('paper_portfolio_state_v2', generation),
        )


def test_v2_state_transition_rejects_rehashed_record_entitlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = {
        'state_mode': 'initial',
        'decision_date': DAYS[0], 'execution_date': DAYS[1],
        'input_state_binding': None,
        'initial_state': {
            'cash': 100.0,
            'holdings': [{
                'instrument': '600000.SH', 'quantity': 10, 'average_cost': 10.0,
                'buy_locked_quantity': 0, 'sellable_quantity': 10,
            }],
        },
    }
    monkeypatch.setattr(
        OrderPlanV2Store, '_read_manifest',
        lambda self, generation: (tmp_path, {'execution_config_generation_id': 'config'}),
    )
    monkeypatch.setattr(
        ExecutionConfigV2Store, '_read_manifest',
        lambda self, generation: (tmp_path, config),
    )
    reader = PaperPortfolioStateV2Store(
        tmp_path / 'paper', action_root=tmp_path, market_root=tmp_path / 'market',
    )
    book = _book()
    book.open_session(DAYS[0])
    book.close_session(DAYS[0], {'600000.SH': 10})
    opening = book.open_portfolio_session(DAYS[1], config['initial_state']['holdings'], 100.0)
    closed = book.close_session(DAYS[1], {'600000.SH': 10})
    manifest = {
        'previous_state_binding': None,
        'action_book_snapshot': closed['snapshot'],
        'corporate_action_ledger': opening['effects']['ledger'] + closed['ledger'],
    }
    result = {
        'order_plan_generation_id': 'plan',
        'decision_date': DAYS[0], 'execution_date': DAYS[1], 'opening_cash': 100.0,
    }
    empty_fills = pd.DataFrame(columns=['side', 'order_state', 'instrument', 'filled_quantity'])
    frame = pd.DataFrame([{
        'instrument': '600000.SH', 'quantity': 10, 'average_cost': 10.0,
        'buy_locked_quantity': 0, 'sellable_quantity': 10,
    }])
    reader._validate_state_transition(manifest, frame, result, empty_fills, book)

    forged = copy.deepcopy(manifest)
    snapshot = forged['action_book_snapshot']
    snapshot['record_shares'][EVENT_ID] = 20
    snapshot['cash_receivables'][EVENT_ID] = 10.0
    snapshot['stock_receivables'][EVENT_ID] = 2
    snapshot['checksum_sha256'] = sha256_json({
        key: value for key, value in snapshot.items() if key != 'checksum_sha256'
    })
    forged['corporate_action_ledger'][0].update({
        'eligible_record_shares': 20, 'cash_receivable_cny': 10.0,
        'stock_receivable_shares': 2,
    })
    forged_book = _book(snapshot=snapshot)
    assert forged_book.expected_closed_ledger() == forged['corporate_action_ledger']
    with pytest.raises(ContractError, match='action transition'):
        reader._validate_state_transition(forged, frame, result, empty_fills, forged_book)


def test_v2_continuation_opening_cash_includes_due_dividend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    book = _book()
    book.open_session(DAYS[0])
    book.close_session(DAYS[0], {'600000.SH': 10})
    for day in DAYS[1:3]:
        book.open_session(day)
        book.close_session(day, {'600000.SH': 10})
    prior = {
        'state_date': DAYS[2], 'cash': 100.0,
        'manifest_digest_sha256': 'e' * 64,
        'action_book_snapshot': book.snapshot(),
    }
    prior_frame = pd.DataFrame([{
        'instrument': '600000.SH', 'quantity': 10, 'average_cost': 10.0,
        'buy_locked_quantity': 0, 'sellable_quantity': 10,
    }])
    monkeypatch.setattr(
        PaperPortfolioStateStore, 'read',
        lambda self, generation: (prior, prior_frame),
    )
    config = {
        'state_mode': 'continuation',
        'decision_date': DAYS[2], 'execution_date': DAYS[3],
        'input_state_binding': {
            'family': 'paper_portfolio_state_v2', 'generation_id': 'd' * 64,
            'manifest_digest_sha256': 'e' * 64, 'as_of_date': DAYS[2],
        },
    }
    reader = ExecutionResultV2Store(
        tmp_path / 'paper', action_root=tmp_path, market_root=tmp_path / 'market',
    )
    open_book, opening = reader._settled_opening(config, _book())
    assert opening['available_cash_cny'] == 105.0
    assert opening['effects']['cash_available_delta_cny'] == 5.0
    assert open_book.stock_receivables[EVENT_ID] == 1
    assert open_book.cash_receivables == {}


def test_v2_state_reader_requires_complete_session_action_ledger(tmp_path: Path) -> None:
    store = BacktestMarketDatasetStore(tmp_path)
    window = {'window_start': date.fromisoformat(DAYS[0]),
              'window_end': date.fromisoformat(DAYS[-1]),
              'sources': {'fixture': 'paper-v2-ledger'}, 'producer': 'test'}
    calendar = store.publish(
        pd.DataFrame({'date': DAYS, 'instrument': ['__calendar__'] * len(DAYS)}),
        dataset_type='calendar', **window,
    )
    actions = store.publish(_panel(), dataset_type='corporate_action_events', **window)
    facts = _facts(tmp_path, DAYS)
    book = PaperCorporateActionBook.from_bound_panels(
        tmp_path,
        action_generation_id=actions['generation_id'],
        action_checksum_sha256=actions['data_checksum_sha256'],
        calendar_generation_id=calendar['generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
        start_date=DAYS[0], end_date=DAYS[-1],
    )
    book.open_session(DAYS[0])
    book.close_session(DAYS[0], {'600000.SH': 10})
    opened = book.open_session(DAYS[1])
    book.close_session(DAYS[1], {'600000.SH': 10})
    manifest = {
        'state_date': DAYS[1],
        'corporate_action_binding': {
            'dataset_type': 'corporate_action_events',
            'dataset_generation_id': actions['generation_id'],
            'data_checksum_sha256': actions['data_checksum_sha256'],
        },
        'action_calendar_binding': {
            'dataset_type': 'calendar',
            'dataset_generation_id': calendar['generation_id'],
            'data_checksum_sha256': calendar['data_checksum_sha256'],
        },
        'execution_facts_binding': facts,
        'action_book_snapshot': book.snapshot(),
        'corporate_action_ledger': opened['ledger'],
    }
    reader = PaperPortfolioStateV2Store(
        tmp_path / 'paper', action_root=tmp_path, market_root=tmp_path / 'market',
    )
    restored = reader._validate_state_actions(manifest)
    with pytest.raises(ContractError, match='complete session schedule'):
        reader._validate_state_actions({**manifest, 'corporate_action_ledger': []})
    empty_holdings = pd.DataFrame(columns=PaperPortfolioStateBuilder.COLUMNS).astype(
        PaperPortfolioStateBuilder.DTYPES
    )
    price = 7.0
    claim_value = sum(restored.stock_receivables.values()) * price
    accounting = {
        **manifest,
        'row_count': 0,
        'columns': PaperPortfolioStateBuilder.COLUMNS,
        'dtypes': PaperPortfolioStateBuilder.DTYPES,
        'logical_fingerprint': sha256_json([]),
        'holdings_value_cny': 0.0,
        'stock_receivable_value_cny': claim_value,
        'valuation_prices': [{'instrument': '600000.SH', 'price': price}],
    }
    reader._validate_state_accounting(accounting, empty_holdings, restored)
    with pytest.raises(ContractError, match='stock claim value differs'):
        reader._validate_state_accounting({**accounting,
            'stock_receivable_value_cny': claim_value + 1.0}, empty_holdings, restored)
