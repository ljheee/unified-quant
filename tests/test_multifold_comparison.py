from __future__ import annotations

import copy
import json

import pandas as pd
import pytest

from uq.errors import ContractError
from uq.evaluation.multifold_comparison import MultifoldComparisonStore
from uq.evaluation.report import EvaluationReportStore
from uq.evaluation.walk_forward import WalkForwardSpec, WalkForwardStore, build_walk_forward_plan


def _sources(tmp_path, *, wrong_result=False, drift=False):
    days = pd.bdate_range('2020-01-02', periods=145).strftime('%Y-%m-%d').tolist()
    plan = build_walk_forward_plan(days, WalkForwardSpec(20, 10, 10),
                                   calendar_binding={'source': 'isolated_fixture'})
    plan_root, report_root = tmp_path / 'plan', tmp_path / 'reports'
    plan_store = WalkForwardStore(plan_root)
    plan_store.publish_plan(plan)
    baseline, candidate, reports = [], [], []
    for index, fold in enumerate(plan['folds']):
        records = []
        for model in range(2):
            records.append({
                'fold_id': fold['fold_id'], 'status': 'passed', 'test_dates': fold['test_dates'],
                'result_content_generation_id': str(index * 2 + model + 1) * 64,
                'result_manifest_digest_sha256': str(index * 2 + model + 1) * 64,
                'dataset_generation_id': str(index + 1) * 64,
                'backtest_generation_id': str(index * 2 + model + 1) * 64,
                'data_root': str(tmp_path / 'inputs'),
            })
        baseline.append(records[0])
        candidate.append(records[1])
        economics = {
            'contract_version': 3, 'schema_version': '3.0.0',
            'cost_model': {'fee': .001 if drift and index == 1 else .0001},
            'execution_model': {'t_plus_one': True}, 'limit_rules': {},
            'initial_capital': 100000., 'risk_constraints': {},
        }
        bindings = {'comparison_config': economics,
                    'benchmark': {'generation_id': records[0]['backtest_generation_id']},
                    'strategy': {'generation_id': records[1]['backtest_generation_id']},
                    'model_comparison': {
            'protocol': 'same_governed_dataset_and_costed_portfolio_v1',
            'candidate_is_strategy_side': True,
            'same_training_data_split_features_and_label': True,
            'same_portfolio_and_requested_window': True,
            'oos_sessions': len(fold['test_dates']),
        }}
        for name, record in zip(('baseline', 'candidate'), records):
            bindings['model_comparison'][name] = {
                'algorithm': 'qlib_linear' if name == 'baseline' else 'qlib_lightgbm',
                'result_generation_id': ('f' * 64 if wrong_result and index == 1 and name == 'candidate'
                                         else record['result_content_generation_id']),
                'result_manifest_digest_sha256': record['result_manifest_digest_sha256'],
                'dataset_generation_id': record['dataset_generation_id'],
                'dataset_data_checksum_sha256': str(index + 1) * 64,
                'backtest_generation_id': record['backtest_generation_id'],
            }
        daily = pd.DataFrame({
            'date': fold['test_dates'], 'strategy_return': [.01] * len(fold['test_dates']),
            'benchmark_return': [0.] * len(fold['test_dates']),
            'invested': [True] * len(fold['test_dates']),
            'turnover': [.1] * len(fold['test_dates']),
        })
        reports.append(EvaluationReportStore(report_root).publish(daily, input_bindings=bindings)['generation_id'])
    baseline_path = plan_store.publish_attempt(plan, baseline, status='passed', error_type=None)
    candidate_path = plan_store.publish_attempt(plan, candidate, status='passed', error_type=None)
    return {
        'plan_root': plan_root, 'plan_generation_id': plan['generation_id'],
        'baseline_attempt_path': baseline_path, 'candidate_attempt_path': candidate_path,
        'fold_reports': [{'root': str(report_root), 'generation_id': generation} for generation in reports],
    }


def test_multifold_reinvested_report_recomputes_and_keeps_fold_boundaries(tmp_path):
    source = _sources(tmp_path)
    store = MultifoldComparisonStore(tmp_path / 'output')
    document = store.publish(**source)
    assert store.read(document['generation_id']) == document
    assert store.publish(**source) == document
    assert len(document['folds']) == 3
    assert document['reinvested_metrics']['overall']['sessions'] == 30
    assert document['reinvested_metrics']['overall']['cumulative_return'] == pytest.approx(1.01 ** 30 - 1)
    assert document['capital_semantics'].startswith('independent_fold_reset_and_reinvest')
    assert not document['qualification']['historical_pit_completeness_verified']
    assert all(fold['metrics']['sessions'] == 10 for fold in document['folds'])


@pytest.mark.parametrize('change,match', [
    ('missing_fold', 'complete passed attempts'),
    ('wrong_result', 'candidate result binding'),
    ('drift', 'cost/capital protocol drifts'),
])
def test_multifold_refuses_incomplete_or_incomparable_sources(tmp_path, change, match):
    source = _sources(tmp_path, wrong_result=change == 'wrong_result', drift=change == 'drift')
    if change == 'missing_fold':
        source['fold_reports'] = source['fold_reports'][:-1]
    with pytest.raises(ContractError, match=match):
        MultifoldComparisonStore(tmp_path / 'output').publish(**source)


def test_multifold_read_refuses_source_or_report_tampering(tmp_path):
    source = _sources(tmp_path)
    store = MultifoldComparisonStore(tmp_path / 'output')
    document = store.publish(**source)
    path = source['baseline_attempt_path']
    original = path.read_bytes()
    attempt = json.loads(original)
    attempt['fold_records'][0]['result_content_generation_id'] = 'f' * 64
    path.write_text(json.dumps(attempt), encoding='utf-8')
    with pytest.raises(ContractError, match='checksum mismatch'):
        store.read(document['generation_id'])
    path.write_bytes(original)
    report_path = EvaluationReportStore(source['fold_reports'][0]['root']).directory_for(
        source['fold_reports'][0]['generation_id']) / 'daily.parquet'
    with report_path.open('ab') as handle:
        handle.write(b'tamper')
    with pytest.raises(ContractError, match='checksum mismatch'):
        store.read(document['generation_id'])


def test_multifold_read_refuses_forged_summary_even_with_recomputed_identity(tmp_path):
    source = _sources(tmp_path)
    store = MultifoldComparisonStore(tmp_path / 'output')
    document = store.publish(**source)
    forged = copy.deepcopy(document)
    forged['reinvested_metrics']['overall']['cumulative_return'] = 999.
    from uq.contracts.gate_contracts import canonical_json, sha256_json
    forged['generation_id'] = sha256_json({k: v for k, v in forged.items() if k != 'generation_id'})
    store._path(forged['generation_id']).write_bytes(canonical_json(forged) + b'\n')
    with pytest.raises(ContractError, match='no longer agrees'):
        store.read(forged['generation_id'])


def test_multifold_store_accepts_root_alias_but_refuses_internal_symlink(tmp_path):
    source = _sources(tmp_path)
    root = tmp_path / 'output'
    document = MultifoldComparisonStore(root).publish(**source)
    alias = tmp_path / 'output-alias'
    alias.symlink_to(root, target_is_directory=True)
    assert MultifoldComparisonStore(alias).read(document['generation_id']) == document
    blocked = tmp_path / 'blocked'
    blocked.mkdir()
    (blocked / 'walk_forward').symlink_to(root / 'walk_forward', target_is_directory=True)
    with pytest.raises(ContractError, match='symbolic links'):
        MultifoldComparisonStore(blocked).publish(**source)
