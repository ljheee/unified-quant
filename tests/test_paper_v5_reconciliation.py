"""V5 account differences come from published v3 paper and v5 backtest stores."""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from tests.test_backtest_v4_corporate_action_engine import DAYS, NAME
from tests.test_backtest_execution_facts import publish_raw
from tests.test_paper_v4_reconciliation import FILL_BUDGET
from tests.test_paper_v5_stage_adapter import _run, _stage
from tests.test_portfolio_layer import _make_quality_decision
from tests.test_research_chain_phase4 import _config_decision, _result_decision
from uq.backtest.engine import BacktestEngine, BacktestResultStore
from uq.backtest.execution_facts import ExecutionFactsStore
from uq.backtest.execution_facts import RawExecutionPriceStore
from uq.contracts.gate_contracts import sha256_json
from uq.errors import ContractError
from uq.evaluation.paper_v4_reconciliation import (
    _same_price_inputs, compare_published_v5_paper_backtest_window,
)
from uq.execution.market_dataset_publisher import MarketDatasetPublisher
from uq.portfolio.builder import TargetWeightStore
from uq.research_chain.owning_contracts import BacktestConfigStore, BacktestMarketDatasetStore


ACCOUNT_BUDGET = {
    f'maximum_{name}_gap': 100000. for name in (
        'cash', 'cash_receivable_cny', 'stock_receivable_value_cny',
        'holdings_value_cny', 'portfolio_value_cny',
        'dividend_tax_payable_cny', 'spendable_cash_cny',
        'total_dividend_tax_cny', 'opening_tax_debit_cny',
        'sale_day_tax_accrual_cny',
    )
}


def _published_pair(root):
    adapter, portfolio, qualities, source_config, review_path = _stage(root)
    target_root = root / 'targets'
    for day in DAYS[:-1]:
        manifest = portfolio.target_weight_manifests[day]
        manifest['run_id'] = '00000000-0000-4000-8000-000000000000'
        TargetWeightStore(target_root).publish(
            manifest, portfolio.target_weight_frames[day],
            quality_decision=_make_quality_decision(),
        )
    paper = _run(adapter, portfolio, qualities, root)
    backtest_root = root / 'actions'
    config = copy.deepcopy(source_config)
    config['backtest_name'] = 'v5-paper-reconciliation-test'
    config['price_source_binding'] = adapter.market.bindings()['bars_daily_v2']
    config['execution_facts_binding'] = adapter.market.v4_execution_facts_binding()
    for field in ('generation_id', 'manifest_digest_sha256',
                  'quality_report_checksum_sha256'):
        config[field] = '0' * 64
    config = BacktestConfigStore(backtest_root).publish(
        config, quality_decision=_config_decision(),
    )
    prices = pd.DataFrame([
        {
            'date': day, 'instrument': NAME,
            'open': float(adapter.market.bars(date.fromisoformat(day)).loc[0, 'open']),
            'close': float(adapter.market.bars(date.fromisoformat(day)).loc[0, 'close']),
            'volume': float(adapter.market.bars(date.fromisoformat(day)).loc[0, 'volume']),
        }
        for day in DAYS
    ]).set_index(['date', 'instrument'])
    _, facts = ExecutionFactsStore(backtest_root).read(
        config['execution_facts_binding']['generation_id']
    )
    action = config['corporate_action_binding']
    events = BacktestMarketDatasetStore(backtest_root).read_frame(
        action['dataset_generation_id'], action['data_checksum_sha256'],
        dataset_type='corporate_action_events',
    )
    backtest, artifacts = BacktestEngine(backtest_root).run(
        config=config, portfolio_definition=portfolio.definition_manifest,
        weight_partitions=portfolio.target_weight_frames,
        price_panel=prices, execution_facts=facts,
        corporate_action_events=events, tax_review_path=review_path,
    )
    BacktestResultStore(backtest_root).publish(
        backtest, artifacts, quality_decision=_result_decision(),
        target_weight_generations=[{
            'decision_date': day,
            'generation_id': portfolio.target_weight_manifests[day]['generation_id'],
            'manifest_digest_sha256': (
                portfolio.target_weight_manifests[day]['manifest_digest_sha256']
            ),
        } for day in DAYS[:-1]],
    )
    pairs = [{
        'execution_result_generation_id': paper.bindings[index + 2]['generation_id'],
        'paper_portfolio_state_generation_id': paper.bindings[index + 3]['generation_id'],
    } for index in range(0, len(paper.bindings), 4)]
    return backtest, pairs, target_root, review_path


def _compare(root, backtest, pairs, target_root, review_path, **overrides):
    args = {
        'backtest_root': root / 'actions',
        'backtest_generation': backtest['generation_id'],
        'paper_root': root / 'paper', 'paper_pairs': pairs,
        'paper_action_root': root / 'actions',
        'paper_market_root': root / 'market',
        'tax_review_path': review_path,
        'fill_budget': FILL_BUDGET, 'account_budget': ACCOUNT_BUDGET,
        'target_root': target_root,
    }
    return compare_published_v5_paper_backtest_window(**{**args, **overrides})


def test_v5_comparison_reads_tax_and_account_lineage(tmp_path, capsys):
    backtest, pairs, target_root, review_path = _published_pair(tmp_path)
    report = _compare(tmp_path, backtest, pairs[::-1], target_root, review_path)
    assert report['profile'] == 'paper_backtest_v5_account_difference_v1'
    assert report['coverage_complete'] is True
    assert len(report['daily']) == len(DAYS) - 1
    assert report['daily'][2]['account']['dividend_tax_payable_cny']['backtest'] > 0
    assert report['daily'][3]['account']['dividend_tax_payable_cny']['backtest'] == 0.
    assert report['daily'][2]['account']['sale_day_tax_accrual_cny']['backtest'] > 0.
    assert report['daily'][3]['account']['opening_tax_debit_cny']['backtest'] > 0.
    assert report['account_maximum_gaps']['total_dividend_tax_cny'] >= 0.
    assert report['budget_status'] == 'within_declared_budget'
    script = Path(__file__).resolve().parents[1] / 'scripts/reconcile_paper_backtest.py'
    spec = importlib.util.spec_from_file_location('v5_reconcile_script', script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    documents = {
        'pairs': pairs, 'fill_budget': FILL_BUDGET,
        'account_budget': ACCOUNT_BUDGET,
    }
    for name, payload in documents.items():
        (tmp_path / f'{name}.json').write_text(json.dumps(payload), encoding='utf-8')
    args = [
        '--backtest-root', str(tmp_path / 'actions'),
        '--backtest-generation', backtest['generation_id'],
        '--paper-root', str(tmp_path / 'paper'),
        '--paper-pairs-json', str(tmp_path / 'pairs.json'),
        '--paper-action-root', str(tmp_path / 'actions'),
        '--paper-market-root', str(tmp_path / 'market'),
        '--paper-tax-review-json', str(review_path),
        '--account-version', '5',
        '--target-root', str(target_root),
        '--budget-json', str(tmp_path / 'fill_budget.json'),
        '--account-budget-json', str(tmp_path / 'account_budget.json'),
    ]
    assert module.main(args) == 0
    assert json.loads(capsys.readouterr().out)['report']['profile'] == (
        'paper_backtest_v5_account_difference_v1'
    )
    cached = subprocess.run(
        [sys.executable, str(script), *args, '--read-cache'],
        cwd=script.parents[1], capture_output=True, text=True,
    )
    assert cached.returncode == 0, cached.stdout + cached.stderr
    args.remove('--paper-tax-review-json')
    args.remove(str(review_path))
    assert module.main(args) == 2
    assert '--paper-tax-review-json' in capsys.readouterr().out


def test_v5_comparison_refuses_wrong_tax_review_or_incomplete_pairs(tmp_path):
    backtest, pairs, target_root, review_path = _published_pair(tmp_path)
    with pytest.raises(ContractError, match='cover every backtest decision'):
        _compare(tmp_path, backtest, pairs[:-1], target_root, review_path)
    with pytest.raises(ContractError, match='issuer tax review'):
        _compare(tmp_path, backtest, pairs, target_root, None)
    review_path.write_text(review_path.read_text(encoding='utf-8') + ' ', encoding='utf-8')
    with pytest.raises(ContractError, match='review'):
        _compare(tmp_path, backtest, pairs, target_root, review_path)


def test_v5_price_sources_can_be_proven_equivalent_by_canonical_lineage(tmp_path):
    canonical_root = tmp_path / 'canonical'
    prices = pd.DataFrame([
        {
            'date': day, 'instrument': NAME, 'open': 10., 'close': 10.,
            'volume': 1000.,
        }
        for day in DAYS
    ]).set_index(['date', 'instrument'])
    publish_raw(canonical_root, prices)
    binding, _ = RawExecutionPriceStore(canonical_root).read_window(
        DAYS[0], DAYS[-1],
    )
    publisher = MarketDatasetPublisher(tmp_path / 'paper-market')
    for day in DAYS:
        canonical = canonical_root / 'canonical/bars_daily/v2' / f'date={day}'
        manifest = json.loads(
            (canonical / 'manifest.json').read_text(encoding='utf-8')
        )
        frame = pd.read_parquet(canonical / 'data.parquet')
        publisher.publish_bars_partition(
            partition_date=date.fromisoformat(day),
            window_start=date.fromisoformat(DAYS[0]),
            window_end=date.fromisoformat(DAYS[-1]),
            source_data_path=canonical / 'data.parquet',
            source_generation_id=manifest['generation_id'],
            source_data_checksum_sha256=manifest['data_checksum_sha256'],
            columns=list(frame.columns), row_count=len(frame),
        )
    config = {'price_source_binding': binding}
    _same_price_inputs(
        canonical_root, tmp_path / 'paper-market', config, DAYS,
    )

    partition = (
        tmp_path / 'paper-market/bars_daily_v2' / DAYS[1]
        / 'manifest.json'
    )
    changed = json.loads(partition.read_text(encoding='utf-8'))
    changed['source_generation_id'] = 'f' * 64
    generation = {
        key: changed[key] for key in (
            'family', 'partition_date', 'window_start', 'window_end',
            'row_count', 'data_checksum_sha256', 'source_generation_id', 'columns',
        )
    }
    changed['generation_id'] = sha256_json(generation)
    unsigned = {key: value for key, value in changed.items()
                if key != 'manifest_digest_sha256'}
    changed['manifest_digest_sha256'] = sha256_json(unsigned)
    partition.write_text(json.dumps(changed), encoding='utf-8')
    with pytest.raises(ContractError, match='price sources differ'):
        _same_price_inputs(
            canonical_root, tmp_path / 'paper-market', config, DAYS,
        )
