"""V3 paper manifests preserve v2 reads while binding gross income and tax state."""
from __future__ import annotations

import copy

import pytest

from tests.test_paper_execution_contracts import _reidentify_paper, _v2_paper
from tests.test_research_v9_paper import _v9_request
from uq.contracts.gate_contracts import sha256_json
from uq.contracts.model_layer import ModelContractLoader, initial_state_provenance_sha256
from uq.errors import ContractError


FAMILIES = ('execution_config', 'order_plan', 'execution_result', 'paper_portfolio_state')
REVIEW = {
    'account_class': 'domestic_individual_ordinary_a_share',
    'review_version': 1, 'review_sha256': 'f' * 64,
    'event_panel_generation_id': 'b' * 64,
    'event_panel_checksum_sha256': 'c' * 64,
}
MODEL = {
    'account_class': 'domestic_individual_ordinary_a_share',
    'tax_payable_rule': 'sale_day_end_of_session',
    'cash_debit_rule': 'next_session_before_orders',
    'spendable_cash_rule': 'reserve_accrued_tax_on_sale_day',
}


def _v3(family: str) -> dict:
    payload = _v2_paper(family)
    payload['contract_version'] = 3
    payload['corporate_action_model']['cash_amount_basis'] = 'issuer_reviewed_gross'
    payload['dividend_tax_review_binding'] = dict(REVIEW)
    payload['dividend_tax_account_model'] = dict(MODEL)
    if family == 'execution_config':
        payload['initial_state']['holdings'] = []
        payload['initial_state']['provenance_sha256'] = initial_state_provenance_sha256(
            payload['initial_state']
        )
    elif family == 'order_plan':
        payload['opening_tax_debit_cny'] = 0.
    elif family == 'execution_result':
        payload.update({
            'opening_tax_debit_cny': 0., 'sale_day_tax_accrual_cny': 0.,
            'closing_tax_payable_cny': 0., 'total_dividend_tax_cny': 0.,
        })
    elif family == 'paper_portfolio_state':
        payload['previous_state_binding']['family'] = 'paper_portfolio_state_v3'
        payload['execution_result_binding']['family'] = 'execution_result_v3'
        action = payload['action_book_snapshot']
        action['record_version'] = 2
        action['kind'] = 'paper_v5_action_book'
        action['dividend_tax_review_binding'] = dict(REVIEW)
        action['checksum_sha256'] = sha256_json({
            key: value for key, value in action.items() if key != 'checksum_sha256'
        })
        tax = {
            'record_version': 1, 'kind': 'paper_v5_domestic_individual_tax_book',
            'event_panel_generation_id': 'b' * 64,
            'event_panel_checksum_sha256': 'c' * 64,
            'dividend_tax_review_binding': dict(REVIEW),
            'last_closed_session': payload['state_date'],
            'dividend_tax_book_state': {
                'state_version': 3, 'last_day': payload['state_date'],
                'settled': [], 'lots': [], 'events': [],
            },
            'payable_cny': 0., 'total_tax_cny': 0.,
        }
        tax['checksum_sha256'] = sha256_json(tax)
        payload.update({
            'dividend_tax_book_snapshot': tax, 'dividend_tax_ledger': [],
            'dividend_tax_payable_cny': 0., 'total_dividend_tax_cny': 0.,
            'spendable_cash_cny': payload['cash'],
        })
    return _reidentify_paper(payload, family)


@pytest.mark.parametrize('family', FAMILIES)
def test_v3_tax_manifests_are_versioned_and_v2_stays_readable(family):
    assert ModelContractLoader.validate(family, _v3(family)) is None
    assert ModelContractLoader.validate(family, _v2_paper(family)) is None


def test_v3_config_requires_empty_initial_holdings_and_gross_cash_basis():
    config = _v3('execution_config')
    held = copy.deepcopy(config)
    held['initial_state']['holdings'] = _v2_paper('execution_config')['initial_state']['holdings']
    held['initial_state']['provenance_sha256'] = initial_state_provenance_sha256(
        held['initial_state']
    )
    with pytest.raises(ContractError):
        ModelContractLoader.validate('execution_config', _reidentify_paper(held, 'execution_config'))
    after_tax = copy.deepcopy(config)
    after_tax['corporate_action_model']['cash_amount_basis'] = 'vendor_after_tax'
    with pytest.raises(ContractError):
        ModelContractLoader.validate(
            'execution_config', _reidentify_paper(after_tax, 'execution_config')
        )
    wrong_panel = copy.deepcopy(config)
    wrong_panel['dividend_tax_review_binding']['event_panel_generation_id'] = '9' * 64
    with pytest.raises(ContractError, match='tax review differs from action panel'):
        ModelContractLoader.validate(
            'execution_config', _reidentify_paper(wrong_panel, 'execution_config')
        )


def test_v3_state_rejects_rehashed_tax_and_nav_forgery():
    state = _v3('paper_portfolio_state')
    forged = copy.deepcopy(state)
    forged['dividend_tax_book_snapshot']['payable_cny'] = 8.
    forged['dividend_tax_book_snapshot']['checksum_sha256'] = sha256_json({
        key: value for key, value in forged['dividend_tax_book_snapshot'].items()
        if key != 'checksum_sha256'
    })
    with pytest.raises(ContractError, match='tax cash and payable'):
        ModelContractLoader.validate(
            'paper_portfolio_state', _reidentify_paper(forged, 'paper_portfolio_state')
        )
    invalid_book = copy.deepcopy(state)
    invalid_book['dividend_tax_book_snapshot']['dividend_tax_book_state'] = {}
    invalid_book['dividend_tax_book_snapshot']['checksum_sha256'] = sha256_json({
        key: value for key, value in invalid_book['dividend_tax_book_snapshot'].items()
        if key != 'checksum_sha256'
    })
    with pytest.raises(ContractError, match='dividend tax snapshot version'):
        ModelContractLoader.validate(
            'paper_portfolio_state', _reidentify_paper(invalid_book, 'paper_portfolio_state')
        )
    wrong_nav = copy.deepcopy(state)
    wrong_nav['portfolio_value_cny'] += 8.
    with pytest.raises(ContractError, match='NAV does not reconcile'):
        ModelContractLoader.validate(
            'paper_portfolio_state', _reidentify_paper(wrong_nav, 'paper_portfolio_state')
        )
    payable = copy.deepcopy(state)
    payable['dividend_tax_book_snapshot']['payable_cny'] = 8.
    payable['dividend_tax_book_snapshot']['total_tax_cny'] = 8.
    payable['dividend_tax_book_snapshot']['checksum_sha256'] = sha256_json({
        key: value for key, value in payable['dividend_tax_book_snapshot'].items()
        if key != 'checksum_sha256'
    })
    payable['dividend_tax_payable_cny'] = 8.
    payable['total_dividend_tax_cny'] = 8.
    payable['spendable_cash_cny'] -= 8.
    payable['portfolio_value_cny'] -= 8.
    payable['dividend_tax_ledger'] = [{
        'date': payable['state_date'], 'instrument': '600000.SH',
        'event': 'sale_day_tax_accrual', 'tax_cny': 8.,
        'cash_delta_cny': 0., 'payable_after_cny': 8.,
    }]
    assert ModelContractLoader.validate(
        'paper_portfolio_state', _reidentify_paper(payable, 'paper_portfolio_state')
    ) is None


def test_v4_template_requires_review_and_empty_initial_holdings():
    template = _v9_request()['paper_execution_template']
    template['template_version'] = '4.0.0'
    template['dividend_tax_review_binding'] = dict(REVIEW)
    template['dividend_tax_account_model'] = dict(MODEL)
    template['corporate_action_model']['cash_amount_basis'] = 'issuer_reviewed_gross'
    template['initial_state']['holdings'] = []
    assert ModelContractLoader.validate('paper_execution_template_v4', template) is None
    template['initial_state']['holdings'] = _v2_paper('execution_config')['initial_state']['holdings']
    with pytest.raises(ContractError):
        ModelContractLoader.validate('paper_execution_template_v4', template)
    template['initial_state']['holdings'] = []
    template['dividend_tax_review_binding']['event_panel_checksum_sha256'] = '9' * 64
    with pytest.raises(ContractError, match='tax review differs from action panel'):
        ModelContractLoader.validate('paper_execution_template_v4', template)
