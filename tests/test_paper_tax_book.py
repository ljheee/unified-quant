"""Paper domestic-individual tax lots survive governed session boundaries."""
from __future__ import annotations

import copy

import pytest

from tests.test_backtest_v5_domestic_individual_tax import DAYS, NAME, _v5_inputs
from uq.contracts.gate_contracts import sha256_json
from uq.errors import ContractError
from uq.execution.corporate_action_book import PaperCorporateActionBook
from uq.execution.paper_tax_book import PaperDomesticIndividualTaxBook


def _bound_books(root):
    config, _prices, _facts, _events, review_path = _v5_inputs(root)
    action = config['corporate_action_binding']
    calendar = config['calendar_binding']
    kwargs = {
        'action_generation_id': action['dataset_generation_id'],
        'action_checksum_sha256': action['data_checksum_sha256'],
        'calendar_generation_id': calendar['generation_id'],
        'calendar_checksum_sha256': calendar['checksum_sha256'],
        'start_date': DAYS[0], 'end_date': DAYS[-1],
        'tax_review_path': review_path,
    }
    action_book = PaperCorporateActionBook.from_bound_panels(root, **kwargs)
    return action_book, PaperDomesticIndividualTaxBook(action_book), kwargs


def _close_pair(action, tax, day, *, before, after, cash):
    action.open_session(day)
    opened = tax.open_session(day, prior_holdings=before, cash_cny=cash)
    action.close_session(day, after)
    closed = tax.close_session(day, closing_holdings=after)
    return opened, closed


def test_paper_tax_accrues_on_sale_and_debits_next_governed_session(tmp_path):
    action, tax, kwargs = _bound_books(tmp_path)
    _close_pair(action, tax, DAYS[0], before={}, after={}, cash=10000.)
    _close_pair(action, tax, DAYS[1], before={}, after={NAME: 100}, cash=10000.)
    opened, closed = _close_pair(
        action, tax, DAYS[2], before={NAME: 100}, after={}, cash=9000.,
    )
    assert opened['tax_debited_cny'] == 0.
    assert closed['ledger'] == [{
        'date': DAYS[2], 'instrument': NAME, 'event': 'sale_day_tax_accrual',
        'tax_cny': 8., 'cash_delta_cny': 0., 'payable_after_cny': 8.,
    }]
    assert closed['tax_payable_cny'] == 8.
    assert closed['total_dividend_tax_cny'] == 8.
    assert closed['snapshot']['dividend_tax_book_state']['events'][0]['bonus_shares'] == 20
    assert closed['snapshot']['dividend_tax_book_state']['events'][0]['capitalization_shares'] == 30

    resumed_action = PaperCorporateActionBook.from_bound_panels(
        tmp_path, **kwargs, snapshot=action.snapshot(),
    )
    resumed_tax = PaperDomesticIndividualTaxBook(resumed_action, snapshot=closed['snapshot'])
    resumed_action.open_session(DAYS[3])
    with pytest.raises(ContractError, match='cannot debit prior-session payable'):
        resumed_tax.open_session(DAYS[3], prior_holdings={}, cash_cny=7.)
    next_open = resumed_tax.open_session(DAYS[3], prior_holdings={}, cash_cny=9660.125)
    assert next_open['cash_after_tax_debit_cny'] == pytest.approx(9652.125)
    assert next_open['ledger'][0]['event'] == 'prior_session_tax_debit'
    resumed_action.close_session(DAYS[3], {})
    assert resumed_tax.close_session(DAYS[3], closing_holdings={})['tax_payable_cny'] == 0.
    due = resumed_action.open_session(DAYS[4])
    assert due['cash_available_delta_cny'] == 20.
    resumed_tax.open_session(DAYS[4], prior_holdings={}, cash_cny=9652.125)
    resumed_action.close_session(DAYS[4], {NAME: 50})
    final = resumed_tax.close_session(DAYS[4], closing_holdings={NAME: 50})
    assert final['snapshot']['dividend_tax_book_state']['lots'][0]['shares'] == 50


def test_paper_tax_requires_reviewed_lots_and_rejects_forged_review_or_cash(tmp_path):
    action, tax, kwargs = _bound_books(tmp_path)
    action.open_session(DAYS[0])
    with pytest.raises(ContractError, match='requires empty holdings or reviewed lots'):
        tax.open_session(DAYS[0], prior_holdings={NAME: 100}, cash_cny=10000.)
    tax.open_session(DAYS[0], prior_holdings={}, cash_cny=10000.)
    action.close_session(DAYS[0], {})
    closed = tax.close_session(DAYS[0], closing_holdings={})
    forged = copy.deepcopy(closed['snapshot'])
    forged['dividend_tax_review_binding']['review_sha256'] = 'f' * 64
    forged['checksum_sha256'] = sha256_json({
        key: value for key, value in forged.items() if key != 'checksum_sha256'
    })
    restored_action = PaperCorporateActionBook.from_bound_panels(
        tmp_path, **kwargs, snapshot=action.snapshot(),
    )
    with pytest.raises(ContractError, match='review or action date mismatch'):
        PaperDomesticIndividualTaxBook(restored_action, snapshot=forged)

    _opened, record_close = _close_pair(
        action, tax, DAYS[1], before={}, after={NAME: 100}, cash=10000.,
    )
    forged_income = copy.deepcopy(record_close['snapshot'])
    forged_income['dividend_tax_book_state']['lots'][0]['cash_income_per_share']['a' * 64] = '999'
    forged_income['checksum_sha256'] = sha256_json({
        key: value for key, value in forged_income.items() if key != 'checksum_sha256'
    })
    restored_action = PaperCorporateActionBook.from_bound_panels(
        tmp_path, **kwargs, snapshot=action.snapshot(),
    )
    with pytest.raises(ContractError, match='lot income differs from reviewed issuer terms'):
        PaperDomesticIndividualTaxBook(restored_action, snapshot=forged_income)


def test_paper_tax_unheld_bonus_event_creates_no_taxable_lot(tmp_path):
    action, tax, _kwargs = _bound_books(tmp_path)
    for day in DAYS:
        _close_pair(action, tax, day, before={}, after={}, cash=10000.)
    assert tax.total_tax_cny == 0.
    assert tax.snapshot()['dividend_tax_book_state']['events'][0]['bonus_shares'] == 0
    assert tax.snapshot()['dividend_tax_book_state']['lots'] == []


def test_paper_tax_direct_review_rejects_malformed_bonus_terms(tmp_path):
    action, _tax, _kwargs = _bound_books(tmp_path)
    for invalid in (None, float('nan'), -1., True):
        review = copy.deepcopy(action.tax_review)
        review['events']['a' * 64]['bonus_face_value_cny'] = invalid
        with pytest.raises(ContractError, match='review income differs'):
            PaperCorporateActionBook(
                action.schedule, action.trading_dates,
                panel_generation_id=action.panel_generation_id,
                panel_checksum_sha256=action.panel_checksum_sha256,
                tax_review=review,
            )


def test_paper_tax_snapshot_does_not_expose_mutable_review_binding(tmp_path):
    action, tax, _kwargs = _bound_books(tmp_path)
    _close_pair(action, tax, DAYS[0], before={}, after={}, cash=10000.)
    snapshot = tax.snapshot()
    snapshot['dividend_tax_review_binding']['review_sha256'] = 'f' * 64
    assert tax.snapshot()['dividend_tax_review_binding'] == action.tax_review_binding
