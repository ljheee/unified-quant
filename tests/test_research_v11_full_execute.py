"""The v11 CLI must run a selected model into matching v5/v3 tax accounts."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
import hashlib
import json
from pathlib import Path
import sys

import pandas as pd
import pytest

from tests.test_backtest_v5_domestic_individual_tax import TAX_MODEL
from tests.test_research_chain_phase2 import (
    _dataset_quality_decision, _label_quality_decision,
    _preprocessing_quality_decision,
)
from tests.test_research_v9_full_execute import (
    _cli_risk_documents,
    _prepare_execution_inputs, _prepare_v9_dataset_inputs, _sample_decision,
)
from uq.backtest.corporate_actions import (
    ACTION_EVENT_COLUMNS, dividend_resolution_coverage_row,
    pure_share_cash_coverage_row, special_action_coverage_row,
)
from uq.contracts.factor_governance import FactorRegistry
from uq.contracts.model_layer import ModelContractLoader, research_contract_identities
from uq.execution.market_dataset_publisher import MarketDatasetPublisher
from uq.factors.store import FactorStore
from uq.models.dataset_writer import DatasetWriter
from uq.models.lightgbm_selection import select_lightgbm_candidate
from uq.models.lightgbm_selection_store import LightGBMSelectionStore
from uq.research_chain.cli import uq_research_run
from uq.research_chain.owning_contracts import BacktestConfigStore, BacktestMarketDatasetStore
from uq.research_chain.provenance import capture_environment


ROOT = Path(__file__).resolve().parents[1]
PAPER_DATES = ['2026-01-29', '2026-01-30']


def _selected_dataset(tmp_path, adapter, plan):
    dataset_result = adapter.run(
        plan,
        runner_identity={'code_fingerprint': '0' * 64,
                         'environment_profile': 'locked-test',
                         'lock_digest_sha256': '0' * 64},
        quality_decision=_dataset_quality_decision(),
        preprocessing_quality_decision=_preprocessing_quality_decision()(
            plan.request['feature_preprocessing_binding']['generation_id']),
        label_quality_decision=_label_quality_decision()(
            plan.request['label_binding']['generation_id']),
        sample_construction_quality_decision=_sample_decision(
            plan.request['sample_construction_binding']['generation_id']),
        created_at='2026-01-30T07:00:00+00:00',
    )
    policy = plan.request['dataset_policy_template']
    return DatasetWriter(tmp_path).read(
        policy['dataset_name'], policy['semantic_version'],
        dataset_result.manifest['generation_id'],
    )


def _upgrade_tax_inputs(tmp_path, plan, old_paper_adapter):
    publisher = old_paper_adapter.market.publisher
    old_config = BacktestConfigStore(tmp_path).read_manifest(
        plan.request['backtest_config_binding']['generation_id']
    )
    start, end = map(date.fromisoformat, PAPER_DATES)
    market_store = BacktestMarketDatasetStore(tmp_path)
    old_event_binding = old_config['corporate_action_binding']
    old_events = market_store.read_frame(
        old_event_binding['dataset_generation_id'],
        old_event_binding['data_checksum_sha256'],
        dataset_type='corporate_action_events',
    )
    coverage = pd.DataFrame([
        special_action_coverage_row(
            start_date=PAPER_DATES[0], end_date=PAPER_DATES[-1],
            source_approval_ref='v11-synthetic-special'),
        dividend_resolution_coverage_row(
            start_date=PAPER_DATES[0], end_date=PAPER_DATES[-1],
            source_approval_ref='v11-synthetic-dividend', review_digest='c' * 64),
        pure_share_cash_coverage_row(
            start_date=PAPER_DATES[0], end_date=PAPER_DATES[-1],
            source_approval_ref='v11-synthetic-pure-share', review_digest='d' * 64),
    ], columns=ACTION_EVENT_COLUMNS)
    events = market_store.publish(
        pd.concat([old_events, coverage], ignore_index=True)[ACTION_EVENT_COLUMNS],
        dataset_type='corporate_action_events', window_start=start, window_end=end,
        sources={'fixture': 'v11-synthetic'}, producer='test',
        dataset_version='6.0.0',
    )
    review_path = tmp_path / 'issuer-review' / 'tax-review.json'
    review_path.parent.mkdir()
    review_path.write_text(json.dumps({
        'review_version': 1,
        'account_class': TAX_MODEL['account_class'],
        'window_start': PAPER_DATES[0], 'window_end': PAPER_DATES[-1],
        'event_panel_generation_id': events['generation_id'],
        'event_panel_checksum_sha256': events['data_checksum_sha256'],
        'source_approval_ref': 'v11-synthetic-empty-dividends',
        'decisions': [],
    }, sort_keys=True) + '\n', encoding='utf-8')
    review_binding = {
        'account_class': TAX_MODEL['account_class'], 'review_version': 1,
        'review_sha256': hashlib.sha256(review_path.read_bytes()).hexdigest(),
        'event_panel_generation_id': events['generation_id'],
        'event_panel_checksum_sha256': events['data_checksum_sha256'],
    }
    config = deepcopy(old_config)
    config['contract_version'] = 5
    config['backtest_name'] = 'v11-synthetic-tax-account'
    config['corporate_action_binding'] = {
        'dataset_type': 'corporate_action_events',
        'dataset_generation_id': events['generation_id'],
        'data_checksum_sha256': events['data_checksum_sha256'],
    }
    config['price_source_binding'] = publisher.build_set_binding(
        'bars_daily_v2', window_start=start, window_end=end,
    )
    config['dividend_tax_review_binding'] = review_binding
    config['dividend_tax_account_model'] = deepcopy(TAX_MODEL)
    for field in ('generation_id', 'manifest_digest_sha256',
                  'quality_report_checksum_sha256'):
        config[field] = '0' * 64
    from tests.test_research_chain_phase4 import _config_decision
    config = BacktestConfigStore(tmp_path).publish(
        config, quality_decision=_config_decision(),
    )
    paper = deepcopy(old_paper_adapter.template)
    paper['template_version'] = '4.0.0'
    paper['corporate_action_binding'] = deepcopy(config['corporate_action_binding'])
    paper['corporate_action_model']['cash_amount_basis'] = 'issuer_reviewed_gross'
    paper['dividend_tax_review_binding'] = deepcopy(review_binding)
    paper['dividend_tax_account_model'] = deepcopy(TAX_MODEL)
    ModelContractLoader.validate('paper_execution_template_v4', paper)
    return config, paper, review_path


def test_v11_cli_executes_selected_model_v5_backtest_and_v3_paper(tmp_path, capsys):
    pytest.importorskip('qlib')
    adapter, plan, _ = _prepare_v9_dataset_inputs(tmp_path, instrument_drift=0.5)
    plan, old_paper_adapter, _, _ = _prepare_execution_inputs(tmp_path, adapter, plan)
    dataset_manifest, dataset_frame = _selected_dataset(tmp_path, adapter, plan)
    params = deepcopy(plan.request['model_definition_template']['hyperparameters'])
    selection_store = LightGBMSelectionStore(tmp_path / 'selection')
    reservation = selection_store.reserve(
        dataset_manifest, [params], seed=7, thread_count=1,
    )
    selection_result = select_lightgbm_candidate(
        dataset_manifest=dataset_manifest, dataset_frame=dataset_frame,
        candidates=[params], seed=7, thread_count=1,
    )
    selection_store.publish(reservation, selection_result)
    from tests.test_lightgbm_selection_store import _selection_decision
    credential = selection_store.publish_credential(
        dataset_manifest['generation_id'],
        _selection_decision(selection_store, dataset_manifest['generation_id']),
    )
    config, paper, review_path = _upgrade_tax_inputs(
        tmp_path, plan, old_paper_adapter,
    )
    request = plan.request
    request['contract_version'] = 11
    request['schema_version'] = '11.0.0'
    request['paper_execution_template'] = paper
    request['backtest_config_binding'].update({
        'generation_id': config['generation_id'],
        'manifest_digest_sha256': config['manifest_digest_sha256'],
    })
    request['model_definition_template']['selection_rule'] = (
        selection_result.receipt['selection_metric']
    )
    model = request['model_definition_template']
    model['template_generation_id'] = model['template_manifest_digest_sha256'] = '0' * 64
    model['template_generation_id'], model['template_manifest_digest_sha256'] = (
        research_contract_identities(model, schema_name='model_definition_template')
    )
    request['selection_credential_binding'] = {
        'family': 'lightgbm_selection_credential',
        'dataset_generation_id': dataset_manifest['generation_id'],
        'result_generation_id': credential['result_generation_id'],
        'generation_id': credential['generation_id'],
    }
    risk_path, risk_policy = _cli_risk_documents(tmp_path)
    request['paper_execution_template']['risk_policy_binding'] = {
        'family': 'risk_policy_v1',
        'generation_id': risk_policy['generation_id'],
        'manifest_digest_sha256': risk_policy['manifest_digest_sha256'],
    }
    days = [value.date() for value in pd.bdate_range('2026-01-05', periods=18)]
    MarketDatasetPublisher(tmp_path / 'market').publish_calendar_snapshot(
        partition_date=days[-1], window_start=days[0], window_end=days[-1],
        sessions=days, primary_source='v11-synthetic',
        independent_source='independent-test',
    )
    environment = capture_environment(ROOT)
    request['environment']['code_fingerprint'] = environment['code_fingerprint']
    request['environment']['environment_lock_digest_sha256'] = (
        environment['environment_lock_digest_sha256']
    )
    request['request_content_generation_id'] = request['manifest_digest_sha256'] = '0' * 64
    request['request_content_generation_id'], request['manifest_digest_sha256'] = (
        research_contract_identities(request, schema_name='research_run_request_v11')
    )
    ModelContractLoader.validate('research_run_request_v11', request)
    factor_manifest = FactorStore(tmp_path, FactorRegistry(ROOT)).read_manifest(
        request['factor_binding']['generation_id']
    )
    request_path = tmp_path / 'v11-request.json'
    request_path.write_text(json.dumps(request), encoding='utf-8')
    provider_script = tmp_path / 'v11-review-provider.py'
    provider_script.write_text('''
import argparse
import inspect
import json
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
for name in ('root', 'project-root', 'factor-generation-id', 'binding-type',
             'subject-generation-id', 'subject-manifest-digest-sha256',
             'output-family', 'provider-config-ref'):
    parser.add_argument('--' + name)
args = parser.parse_args()
sys.path.insert(0, args.project_root)
from tests.test_paper_v3_stores import _review as paper_review
from tests.test_research_v9_full_execute import _execution_decisions
from uq.contracts.factor_governance import FactorRegistry
from uq.factors.store import FactorStore

factor = FactorStore(Path(args.root), FactorRegistry(Path(args.project_root))).read_manifest(
    args.factor_generation_id
)
decisions = _execution_decisions(factor)
binding = args.binding_type
if binding in {'execution_config_v3', 'order_plan_v3',
               'execution_result_v3', 'paper_portfolio_state_v3'}:
    decision = paper_review(binding, args.subject_generation_id)
else:
    decision = decisions.get(binding, decisions.get(args.output_family))
    if decision is None:
        families = {'factor_v1': 'factor_partition', 'label_set_v1': 'label_set',
                    'feature_preprocessing_v1': 'feature_preprocessing',
                    'sample_construction_v1': 'sample_construction',
                    'backtest_config_v1': 'backtest_config'}
        decision = decisions.get(families.get(binding, ''))
    if decision is None:
        raise SystemExit('no decision for ' + binding)
    if callable(decision):
        required = [parameter for parameter in inspect.signature(decision).parameters.values()
                    if parameter.default is inspect.Parameter.empty]
        decision = (decision(args.subject_generation_id,
                             args.subject_manifest_digest_sha256)
                    if len(required) > 1 else decision(args.subject_generation_id))
print(json.dumps(decision))
''', encoding='utf-8')
    provider_path = tmp_path / 'v11-provider.json'
    provider_path.write_text(json.dumps({
        'provider_id': 'external-model-quality-reviewer-v1',
        'provider_config_ref': 'v11-synthetic-test',
        'provider_command': [
            sys.executable, str(provider_script), '--root', str(tmp_path),
            '--project-root', str(ROOT), '--factor-generation-id',
            factor_manifest['generation_id'],
        ],
    }), encoding='utf-8')
    exit_code = uq_research_run([
        '--project-root', str(ROOT), '--data-root', str(tmp_path),
        '--mode', 'execute', '--request-json', str(request_path),
        '--decision-provider-json', str(provider_path),
        '--membership-root', str(tmp_path / 'membership'),
        '--market-dataset-root', str(tmp_path / 'market'),
        '--paper-risk-documents-json', str(risk_path),
        '--paper-tax-review-json', str(review_path),
        '--selection-store', str(tmp_path / 'selection'), '--qlib-kernels', '1',
    ])
    assert exit_code == 0
    outcome = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert outcome['status'] == 'published'
    from uq.research_chain.resolver import FileResearchRunStore
    result = FileResearchRunStore(tmp_path).read_result(
        outcome['result_content_generation_id'], outcome['manifest_digest_sha256'],
    )
    assert result['contract_version'] == 11
    assert result['final_status'] == 'passed'
    from uq.backtest.engine import BacktestResultStore
    backtest_stage = next(
        stage for stage in result['stage_records']
        if stage['stage'] == 'backtest_execution'
    )
    backtest_binding = next(
        binding for binding in backtest_stage['output_bindings']
        if binding['output_family'] == 'backtest_result'
    )
    backtest, _ = BacktestResultStore(tmp_path).read(
        backtest_binding['generation_id']
    )
    assert backtest['contract_version'] == 5
    assert backtest['dividend_tax_review_binding'] == config['dividend_tax_review_binding']
    paper_state = next(
        stage for stage in result['stage_records']
        if stage['stage'] == 'paper_execution'
    )
    assert len(paper_state['output_bindings']) == 4
    assert all('-v3/' in item['physical_path'] for item in paper_state['output_bindings'])
    from uq.execution.stores import ExecutionConfigV3Store
    config_binding = next(
        binding for binding in paper_state['output_bindings']
        if binding['output_family'] == 'execution_config'
    )
    paper_config = ExecutionConfigV3Store(
        tmp_path / 'paper-execution', action_root=tmp_path,
        market_root=tmp_path / 'market', tax_review_path=review_path,
    ).read(config_binding['generation_id'])
    assert paper_config['contract_version'] == 3
    assert paper_config['dividend_tax_review_binding'] == config['dividend_tax_review_binding']
