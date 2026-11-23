from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from tests.test_paper_execution_research_stage_runner import (
    _plan, _risk_source, _target_manifest,
)
from tests.test_paper_corporate_action_book import _panel
from tests.test_paper_execution_v2_stores import _actions, _market, _review
from tests.test_paper_execution_contracts import _v2_paper
from uq.errors import ContractError
from uq.execution.market_source import PublishedPaperV4MarketData
from uq.execution.stores import (
    ExecutionConfigV2Store, ExecutionResultV2Store,
    OrderPlanV2Store, PaperPortfolioStateV2Store,
)
from uq.execution.v4_stage_adapter import PaperV4StageAdapter
from uq.research_chain.resolver import FileResearchRunStore


def _stage(tmp_path: Path, event: dict | None = None):
    days = ['2026-01-05', '2026-01-06', '2026-01-07']
    paper_root = tmp_path / 'paper'
    action_root = tmp_path / 'actions'
    market_root = tmp_path / 'market'
    calendar, actions, facts = _actions(action_root, event, days=days)
    publisher = _market(market_root, days).publisher
    market = PublishedPaperV4MarketData(
        publisher,
        window_start=date.fromisoformat(days[0]),
        window_end=date.fromisoformat(days[-1]),
        action_root=action_root,
        action_generation_id=actions['generation_id'],
        action_checksum_sha256=actions['data_checksum_sha256'],
        action_calendar_generation_id=calendar['generation_id'],
        action_calendar_checksum_sha256=calendar['data_checksum_sha256'],
        execution_facts_binding=facts,
    )
    config = _v2_paper('execution_config')
    template = {
        key: config[key] for key in (
            'market', 'lot_size', 'fee_policy', 'price_policy',
            'quantity_policy', 'initial_state', 'data_delay_policy',
            'data_delay_reason', 'serialization_profiles',
            'corporate_action_model',
        )
    }
    template.update({
        'market_data_binding': market.bindings()['bars_daily_v2'],
        'calendar_binding': market.bindings()['trading_calendar_snapshot_v1'],
        'suspension_binding': market.bindings()['suspension_snapshot_v1'],
        'corporate_action_binding': market.v4_action_binding(),
        'action_calendar_binding': market.v4_action_calendar_binding(),
        'execution_facts_binding': market.v4_execution_facts_binding(),
        'risk_policy_binding': json.loads(
            (Path(__file__).parents[1] /
             'config/schemas/fixtures/paper-execution/risk_decision-valid.json').read_text()
        )['risk_policy_binding'],
    })
    stores = {
        'config_store': ExecutionConfigV2Store(
            paper_root, action_root=action_root, market_root=market_root,
        ),
        'plan_store': OrderPlanV2Store(
            paper_root, action_root=action_root, market_root=market_root,
        ),
        'result_store': ExecutionResultV2Store(
            paper_root, action_root=action_root, market_root=market_root,
        ),
        'state_store': PaperPortfolioStateV2Store(
            paper_root, action_root=action_root, market_root=market_root,
        ),
    }
    adapter = PaperV4StageAdapter(template, market=market, **stores)
    frames = {
        day: pd.DataFrame({'instrument': ['000001.XSHE'], 'weight': [0.5]})
        for day in days[:-1]
    }
    portfolio = SimpleNamespace(
        definition_manifest={'generation_id': '1' * 64},
        target_weight_frames=frames,
        target_weight_manifests={
            day: _target_manifest(frame, day) for day, frame in frames.items()
        },
    )
    def quality_for(family: str):
        def resolve(generation: str, _content: str | None = None):
            return _review(family + '_v2', generation)
        return resolve

    qualities = {
        family: quality_for(family)
        for family in ('execution_config', 'order_plan', 'execution_result', 'paper_portfolio_state')
    }
    return adapter, portfolio, qualities, days


def test_v4_stage_publishes_two_sessions_through_v2_owning_stores(tmp_path: Path) -> None:
    adapter, portfolio, qualities, days = _stage(tmp_path)
    (tmp_path / 'runs').mkdir()
    result = adapter.run(
        _plan(), portfolio_stage_result=portfolio,
        decision_dates=days[:-1], market=adapter.market,
        quality_decisions=qualities,
        run_store=FileResearchRunStore(tmp_path / 'runs'),
        risk_decision_source=_risk_source(),
        runner_identity={
            'code_fingerprint': 'e' * 64,
            'environment_profile': 'locked-test',
            'lock_digest_sha256': 'f' * 64,
        },
        created_at='2026-01-01T00:00:00+00:00',
    )
    assert len(result.bindings) == 8
    assert result.decision_dates == days[:-1]
    assert [row['output_family'] for row in result.bindings[:4]] == [
        'execution_config', 'order_plan', 'execution_result', 'paper_portfolio_state',
    ]
    state1, _ = adapter.state_store.read(result.bindings[3]['generation_id'])
    state2, frame2 = adapter.state_store.read(result.bindings[7]['generation_id'])
    config2 = adapter.config_store.read(result.bindings[4]['generation_id'])
    assert config2['input_state_binding']['generation_id'] == state1['generation_id']
    assert state2['state_date'] == days[-1]
    assert state2['portfolio_value_cny'] == state2['cash'] + frame2['market_value'].sum()
    assert all('-v2/' in row['physical_path'] for row in result.bindings)
    retry = adapter.run(
        _plan(), portfolio_stage_result=portfolio,
        decision_dates=days[:-1], market=adapter.market,
        quality_decisions=qualities,
        run_store=FileResearchRunStore(tmp_path / 'runs'),
        risk_decision_source=_risk_source(),
        runner_identity={
            'code_fingerprint': 'e' * 64,
            'environment_profile': 'locked-test',
            'lock_digest_sha256': 'f' * 64,
        },
        created_at='2026-01-01T00:00:00+00:00',
    )
    assert retry.bindings == result.bindings


def test_v4_stage_rejects_decision_gap_before_first_publication(tmp_path: Path) -> None:
    adapter, portfolio, qualities, days = _stage(tmp_path)
    with pytest.raises(ContractError, match='cover every governed session'):
        adapter.run(
            _plan(), portfolio_stage_result=portfolio,
            decision_dates=[days[0]], market=adapter.market,
            quality_decisions=qualities,
            run_store=FileResearchRunStore(tmp_path / 'runs'),
            risk_decision_source=_risk_source(),
            runner_identity={
                'code_fingerprint': 'e' * 64,
                'environment_profile': 'locked-test',
                'lock_digest_sha256': 'f' * 64,
            },
            created_at='2026-01-01T00:00:00+00:00',
        )
    assert not (tmp_path / 'paper' / 'execution-configs-v2').exists()


def test_v4_stage_rejects_wrong_target_day_before_publication(tmp_path: Path) -> None:
    adapter, portfolio, qualities, days = _stage(tmp_path)
    portfolio.target_weight_manifests[days[1]]['decision_date'] = days[0]
    with pytest.raises(ContractError, match='another decision date'):
        adapter.run(
            _plan(), portfolio_stage_result=portfolio,
            decision_dates=days[:-1], market=adapter.market,
            quality_decisions=qualities,
            run_store=FileResearchRunStore(tmp_path / 'runs'),
            risk_decision_source=_risk_source(),
            runner_identity={
                'code_fingerprint': 'e' * 64,
                'environment_profile': 'locked-test',
                'lock_digest_sha256': 'f' * 64,
            },
            created_at='2026-01-01T00:00:00+00:00',
        )
    assert not (tmp_path / 'paper' / 'execution-configs-v2').exists()


def test_v4_stage_refuses_an_empty_decision_window(tmp_path: Path) -> None:
    adapter, portfolio, qualities, days = _stage(tmp_path)
    adapter.market.sessions = lambda: [date.fromisoformat(days[0])]
    with pytest.raises(ContractError, match='cover every governed session'):
        adapter.run(
            _plan(), portfolio_stage_result=portfolio,
            decision_dates=[], market=adapter.market,
            quality_decisions=qualities,
            run_store=SimpleNamespace(publish_state=lambda *args, **kwargs: pytest.fail(
                'empty paper stage was published'
            )),
            risk_decision_source=_risk_source(),
            runner_identity={
                'code_fingerprint': 'e' * 64,
                'environment_profile': 'locked-test',
                'lock_digest_sha256': 'f' * 64,
            },
            created_at='2026-01-01T00:00:00+00:00',
        )


def test_v4_stage_settles_cross_session_cash_and_stock_claims(tmp_path: Path) -> None:
    event = _panel().loc[lambda rows: rows['event_type'] == 'dividend'].iloc[0].to_dict()
    event.update({
        'instrument': '000001.XSHE',
        'record_date': '2026-01-05', 'ex_date': '2026-01-06',
        'pay_date': '2026-01-07', 'div_listdate': '2026-01-07',
        'source_announcement_date': '2026-01-05',
        'implementation_announcement_date': '2026-01-05',
    })
    adapter, portfolio, qualities, days = _stage(tmp_path, event)
    (tmp_path / 'runs').mkdir()
    result = adapter.run(
        _plan(), portfolio_stage_result=portfolio,
        decision_dates=days[:-1], market=adapter.market,
        quality_decisions=qualities,
        run_store=FileResearchRunStore(tmp_path / 'runs'),
        risk_decision_source=_risk_source(),
        runner_identity={
            'code_fingerprint': 'e' * 64,
            'environment_profile': 'locked-test',
            'lock_digest_sha256': 'f' * 64,
        },
        created_at='2026-01-01T00:00:00+00:00',
    )
    state1, _ = adapter.state_store.read(result.bindings[3]['generation_id'])
    state2, frame2 = adapter.state_store.read(result.bindings[7]['generation_id'])
    result2, _ = adapter.result_store.read(result.bindings[6]['generation_id'])
    assert state1['cash_receivable_cny'] == 500.0
    assert state1['stock_receivable_shares'] == 100
    assert state2['cash_receivable_cny'] == 0.0
    assert state2['stock_receivable_shares'] == 0
    assert frame2.loc[0, 'buy_locked_quantity'] >= 100
    assert result2['opening_cash'] == state1['cash'] + 500.0
