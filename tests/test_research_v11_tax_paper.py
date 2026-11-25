"""V11 routes reviewed domestic-individual paper tax through v3 stores."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.test_backtest_v4_corporate_action_engine import DAYS
from tests.test_paper_v5_stage_adapter import _stage
from tests.test_research_chain_phase4 import _config_decision
from tests.test_research_v9_paper import _v9_request
from uq.contracts.model_layer import ModelContractLoader, research_contract_identities
from uq.errors import ContractError
from uq.research_chain.adapters import BacktestStageAdapter
from uq.research_chain.cli import _dry_run, _execute
from uq.research_chain.contracts import research_request_schema_name
from uq.research_chain.owning_contracts import BacktestConfigStore
from uq.research_chain.resolver import ResearchChainRequestResolver, ResearchResolutionError, stage_plan_for_request


def _request(tmp_path):
    adapter, _, _, source_config, review_path = _stage(tmp_path)
    action_root = tmp_path / 'actions'
    config = deepcopy(source_config)
    config['price_source_binding'] = adapter.market.bindings()['bars_daily_v2']
    config['execution_facts_binding'] = adapter.market.v4_execution_facts_binding()
    for field in ('generation_id', 'manifest_digest_sha256',
                  'quality_report_checksum_sha256'):
        config[field] = '0' * 64
    config = BacktestConfigStore(action_root).publish(
        config, quality_decision=_config_decision(),
    )
    request = _v9_request()
    request['contract_version'] = 11
    request['schema_version'] = '11.0.0'
    request['window_start_date'] = '2024-12-01'
    request['window_end_date'] = DAYS[-1]
    request['dataset_policy_template']['split_policy']['splits'] = [
        {'name': 'train', 'start_date': '2024-12-02', 'end_date': '2024-12-13'},
        {'name': 'validation', 'start_date': '2024-12-16', 'end_date': '2024-12-27'},
        {'name': 'test', 'start_date': DAYS[0], 'end_date': DAYS[-2]},
    ]
    template = request['dataset_policy_template']
    template['template_generation_id'] = template['template_manifest_digest_sha256'] = '0' * 64
    template['template_generation_id'], template['template_manifest_digest_sha256'] = (
        research_contract_identities(template, schema_name='dataset_policy_template')
    )
    request['paper_execution_template'] = deepcopy(adapter.template)
    request['backtest_config_binding'] = {
        'family': 'backtest_config', 'generation_id': config['generation_id'],
        'manifest_digest_sha256': config['manifest_digest_sha256'],
    }
    request['selection_credential_binding'] = {
        'family': 'lightgbm_selection_credential',
        'dataset_generation_id': 'a' * 64,
        'result_generation_id': 'b' * 64,
        'generation_id': 'c' * 64,
    }
    request['request_content_generation_id'] = request['manifest_digest_sha256'] = '0' * 64
    request['request_content_generation_id'], request['manifest_digest_sha256'] = (
        research_contract_identities(request, schema_name='research_run_request_v11')
    )
    return request, adapter, review_path


def test_v11_schema_dry_run_and_owning_tax_preflight(tmp_path):
    request, adapter, review_path = _request(tmp_path)
    assert research_request_schema_name(request) == 'research_run_request_v11'
    ModelContractLoader.validate('research_run_request_v11', request)
    assert stage_plan_for_request(request) == stage_plan_for_request({'contract_version': 10})
    assert _dry_run(request, data_root=tmp_path)['status'] == 'dry_run_published'
    resolver = ResearchChainRequestResolver(
        {'backtest_config': BacktestConfigStore(tmp_path / 'actions')},
        market_dataset_store=adapter.market.publisher,
        paper_action_root=tmp_path / 'actions', paper_tax_review_path=review_path,
    )
    resolver._verify_v9_paper_bindings(request, expected_sessions=DAYS)
    backtest_config = BacktestConfigStore(tmp_path / 'actions').read_manifest(
        request['backtest_config_binding']['generation_id']
    )
    backtest_stage = BacktestStageAdapter(
        backtest_engine=None, backtest_result_store=None,
        backtest_config_store=BacktestConfigStore(tmp_path / 'actions'),
        run_store=None, adjusted_price_store=None, market_dataset_store=None,
        paper_market_publisher=adapter.market.publisher,
        paper_tax_review_path=review_path,
    )
    bars, facts = backtest_stage._v5_input_frames(backtest_config)
    assert sorted(bars['date'].astype(str).unique().tolist()) == DAYS
    assert sorted(facts['date'].astype(str).unique().tolist()) == DAYS
    altered_config = deepcopy(backtest_config)
    altered_config['price_source_binding']['set_digest_sha256'] = '0' * 64
    with pytest.raises(ContractError):
        backtest_stage._v5_input_frames(altered_config)
    resolver.stores_by_output_family['backtest_config'] = SimpleNamespace(
        read_manifest=lambda _generation: {**backtest_config, 'contract_version': 4}
    )
    with pytest.raises(ResearchResolutionError, match='differ from v5 backtest'):
        resolver._verify_v9_paper_bindings(request)
    resolver.stores_by_output_family['backtest_config'] = BacktestConfigStore(
        tmp_path / 'actions'
    )
    resolver.paper_tax_review_path = None
    with pytest.raises(ResearchResolutionError, match='issuer tax review'):
        resolver._verify_v9_paper_bindings(request)
    resolver.paper_tax_review_path = review_path
    changed = deepcopy(request)
    changed['paper_execution_template']['dividend_tax_review_binding']['review_sha256'] = '0' * 64
    with pytest.raises(ResearchResolutionError, match='issuer review differs'):
        resolver._verify_v9_paper_bindings(changed)
    changed = deepcopy(request)
    changed['backtest_config_binding']['generation_id'] = '0' * 64
    with pytest.raises(ResearchResolutionError):
        resolver._verify_v9_paper_bindings(changed)


def test_v11_cli_requires_v3_paper_reviews_and_tax_document(tmp_path):
    request, _, _ = _request(tmp_path)
    with pytest.raises(ResearchResolutionError, match='signed LightGBM selection store'):
        ResearchChainRequestResolver({}).resolve(request)
    old_template = deepcopy(request)
    old_template['paper_execution_template']['template_version'] = '3.0.0'
    with pytest.raises(ContractError):
        ModelContractLoader.validate('research_run_request_v11', old_template)
    kwargs = dict(
        request=request, decisions_document={'quality_decisions': {}},
        scores_document=None, project_root=tmp_path, data_root=tmp_path,
        selection_store_root=tmp_path / 'selection',
    )
    with pytest.raises(ContractError, match='execution_config_v3'):
        _execute(**kwargs)
    for family in ('execution_config', 'order_plan', 'execution_result',
                   'paper_portfolio_state'):
        kwargs['decisions_document']['quality_decisions'][family + '_v3'] = {}
    with pytest.raises(ContractError, match='paper-tax-review-json'):
        _execute(**kwargs)
