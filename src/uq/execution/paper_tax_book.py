"""Session transition for a domestic-individual paper dividend-tax account.

The caller retains the cash and holdings ledger. This component carries FIFO
tax lots, reviewed dividend entitlements and a sale-day payable across paper
sessions; the payable is debited before orders on the next governed session.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from ..backtest.dividend_tax import DomesticIndividualDividendTaxBook
from ..backtest.engine_v3 import _cent
from ..contracts.gate_contracts import sha256_json
from ..errors import ContractError
from .corporate_action_book import PaperCorporateActionBook


_SNAPSHOT_FIELDS = {
    'record_version', 'kind', 'event_panel_generation_id',
    'event_panel_checksum_sha256', 'dividend_tax_review_binding',
    'last_closed_session', 'dividend_tax_book_state', 'payable_cny',
    'total_tax_cny', 'checksum_sha256',
}


def _holdings(values: Mapping[str, int]) -> dict[str, int]:
    if not isinstance(values, Mapping):
        raise ContractError('paper tax holdings must be a mapping')
    result: dict[str, int] = {}
    for name, quantity in values.items():
        if (not isinstance(name, str) or not name
                or type(quantity) is not int or quantity < 0):
            raise ContractError('paper tax holdings must be nonnegative whole shares')
        if quantity:
            result[name] = quantity
    return result


def _money(value: Any, label: str) -> float:
    if type(value) not in {int, float}:
        raise ContractError(f'paper tax {label} must be finite and nonnegative')
    try:
        result = float(value)
    except OverflowError as exc:
        raise ContractError(f'paper tax {label} must be finite and nonnegative') from exc
    if not math.isfinite(result) or result < 0:
        raise ContractError(f'paper tax {label} must be finite and nonnegative')
    return result


class PaperDomesticIndividualTaxBook:
    """Advance only with a matching reviewed, tax-aware action book.

    An initial account must have no shares: existing holdings require an
    independently reviewed acquisition-lot history, which is not inferred from
    average cost or the first paper session. A continuation restores its exact
    tax-book snapshot and checks lot shares against published holdings at open.
    """

    def __init__(self, action_book: PaperCorporateActionBook, *,
                 snapshot: Mapping[str, Any] | None = None) -> None:
        if action_book.tax_review is None or action_book.tax_review_binding is None:
            raise ContractError('paper domestic-individual tax requires a reviewed action book')
        self.action_book = action_book
        self.book = DomesticIndividualDividendTaxBook()
        self.payable_cny = 0.
        self.total_tax_cny = 0.
        self.last_closed_session: str | None = None
        self.open_day: str | None = None
        if snapshot is not None:
            self._restore(snapshot)

    def _lot_shares_match(self, holdings: Mapping[str, int]) -> None:
        expected = _holdings(holdings)
        actual = {row['instrument'] for row in self.book.snapshot()['lots']}
        if any(self.book.shares(name) != expected.get(name, 0)
               for name in set(expected) | actual):
            raise ContractError('paper tax lots differ from account holdings')

    def _restore(self, snapshot: Mapping[str, Any]) -> None:
        action = self.action_book
        if (not isinstance(snapshot, Mapping) or set(snapshot) != _SNAPSHOT_FIELDS
                or snapshot.get('record_version') != 1
                or snapshot.get('kind') != 'paper_v5_domestic_individual_tax_book'
                or snapshot.get('event_panel_generation_id') != action.panel_generation_id
                or snapshot.get('event_panel_checksum_sha256') != action.panel_checksum_sha256
                or snapshot.get('dividend_tax_review_binding') != action.tax_review_binding
                or snapshot.get('last_closed_session') != action.last_closed_session):
            raise ContractError('paper tax snapshot version, review or action date mismatch')
        if snapshot['checksum_sha256'] != sha256_json({
            key: value for key, value in snapshot.items() if key != 'checksum_sha256'
        }):
            raise ContractError('paper tax snapshot checksum mismatch')
        book = DomesticIndividualDividendTaxBook.from_snapshot(
            snapshot['dividend_tax_book_state'],
        )
        book_state = book.snapshot()
        if book_state['state_version'] != 3:
            raise ContractError('paper tax continuation requires the current FIFO lot version')
        if (book_state['last_day'] is not None
                and book_state['last_day'] > snapshot['last_closed_session']):
            raise ContractError('paper tax lots are newer than the closed action session')
        if {event['event_id'] for event in book_state['events']} != set(action.record_shares):
            raise ContractError('paper tax entitlements differ from recorded action shares')
        for event in book_state['events']:
            source = action.events.get(event['event_id'])
            reviewed = action.tax_review['events'].get(event['event_id'])
            eligible = action.record_shares.get(event['event_id'])
            bonus_raw = (eligible * reviewed['bonus_shares_per_share']
                         if reviewed is not None and eligible is not None else None)
            total_raw = (eligible * source['stock_div_per_share']
                         if source is not None and eligible is not None else None)
            bonus = round(bonus_raw) if bonus_raw is not None else None
            issued = round(total_raw) if total_raw is not None else None
            if (source is None or event['instrument'] != source['instrument']
                    or event['record_date'] != source['record_date']
                    or event['ex_date'] != source['ex_date']
                    or reviewed is None or eligible is None
                    or abs(bonus_raw - bonus) > 1e-9
                    or abs(total_raw - issued) > 1e-9
                    or event['bonus_shares'] != bonus
                    or event['capitalization_shares'] != issued - bonus
                    or event['active'] != (source['ex_date'] <= snapshot['last_closed_session'])
                    or book.is_stock_listed(event['event_id']) != (
                        issued > 0 and source['div_listdate'] is not None
                        and source['div_listdate'] <= snapshot['last_closed_session']
                    )):
                raise ContractError('paper tax entitlement differs from reviewed action schedule')
            for lot in book_state['lots']:
                if lot['instrument'] != event['instrument']:
                    continue
                earns = lot['acquired_on'] <= event['record_date']
                expected_cash = (Decimal(str(reviewed['gross_cash_per_share'])) if earns else None)
                expected_bonus = (
                    Decimal(str(reviewed['bonus_face_value_cny'])) * bonus / eligible
                    if earns and eligible else None
                )
                actual_cash = lot['cash_income_per_share'].get(event['event_id'])
                actual_bonus = lot['bonus_income_per_share'].get(event['event_id'])
                if (lot['income_per_share']
                        or (Decimal(actual_cash) if actual_cash is not None else None) != expected_cash
                        or (Decimal(actual_bonus) if actual_bonus is not None else None) != expected_bonus):
                    raise ContractError('paper tax lot income differs from reviewed issuer terms')
        self.book = book
        self.payable_cny = _money(snapshot['payable_cny'], 'payable')
        self.total_tax_cny = _money(snapshot['total_tax_cny'], 'total tax')
        if self.payable_cny > self.total_tax_cny + 1e-8:
            raise ContractError('paper tax payable exceeds cumulative tax')
        self.last_closed_session = snapshot['last_closed_session']

    def open_session(self, day: str, *, prior_holdings: Mapping[str, int],
                     cash_cny: float) -> dict[str, Any]:
        action = self.action_book
        if (self.open_day is not None or action.open_day != day
                or action.last_closed_session != self.last_closed_session):
            raise ContractError('paper tax opening differs from action-book session')
        before = _holdings(prior_holdings)
        if self.last_closed_session is None and before:
            raise ContractError('initial paper tax account requires empty holdings or reviewed lots')
        self._lot_shares_match(before)
        cash = _money(cash_cny, 'opening cash')
        if cash + 1e-9 < self.payable_cny:
            raise ContractError('paper tax account cannot debit prior-session payable')
        debit = self.payable_cny
        ledger = []
        if debit:
            ledger.append({
                'date': day, 'instrument': '', 'event': 'prior_session_tax_debit',
                'tax_cny': 0., 'cash_delta_cny': -debit, 'payable_after_cny': 0.,
            })
        for event in action.schedule['ex_events'].get(day, []):
            self.book.activate(day=day, event_id=event['event_id'])
        for event in action.schedule['listing_events'].get(day, []):
            if action.record_shares.get(event['event_id'], 0) * event['stock_div_per_share']:
                self.book.issue_listed_stock(day=day, event_id=event['event_id'])
        self.payable_cny = 0.
        self.open_day = day
        # Fees and tax liabilities are rounded to cents, while the cash ledger
        # retains fractional proceeds from execution-price arithmetic. The v5
        # backtest uses the same convention; rounding here would create a daily
        # paper/backtest drift even when every fill is identical.
        return {'cash_after_tax_debit_cny': cash - debit,
                'tax_debited_cny': debit, 'ledger': ledger}

    def close_session(self, day: str, *, closing_holdings: Mapping[str, int]) -> dict[str, Any]:
        action = self.action_book
        if (self.open_day != day or action.open_day is not None
                or action.last_closed_session != day):
            raise ContractError('paper tax close differs from action-book close')
        closing = _holdings(closing_holdings)
        names = set(closing) | {row['instrument'] for row in self.book.snapshot()['lots']}
        ledger = []
        for name in sorted(names):
            change = closing.get(name, 0) - self.book.shares(name)
            assessment = self.book.apply_daily_net_change(
                day=day, instrument=name, shares=change,
            )
            if assessment is not None and assessment['tax_cny']:
                tax = assessment['tax_cny']
                self.payable_cny = _cent(self.payable_cny + tax)
                self.total_tax_cny = _cent(self.total_tax_cny + tax)
                ledger.append({
                    'date': day, 'instrument': name,
                    'event': 'sale_day_tax_accrual', 'tax_cny': tax,
                    'cash_delta_cny': 0., 'payable_after_cny': self.payable_cny,
                })
        for event in action.schedule['record_events'].get(day, []):
            eligible = action.record_shares[event['event_id']]
            reviewed = action.tax_review['events'][event['event_id']]
            bonus_raw = eligible * reviewed['bonus_shares_per_share']
            total_raw = eligible * event['stock_div_per_share']
            bonus, issued = round(bonus_raw), round(total_raw)
            if (abs(bonus_raw - bonus) > 1e-9 or abs(total_raw - issued) > 1e-9
                    or bonus > issued):
                raise ContractError('paper tax dividend stock components require whole shares')
            self.book.record_entitlement(
                day=day, ex_date=event['ex_date'], event_id=event['event_id'],
                instrument=event['instrument'], eligible_shares=eligible,
                gross_cash_per_share=reviewed['gross_cash_per_share'],
                bonus_shares=bonus, capitalization_shares=issued - bonus,
                bonus_face_value_cny=(reviewed['bonus_face_value_cny'] if bonus else 0),
            )
        self._lot_shares_match(closing)
        self.last_closed_session = day
        self.open_day = None
        return {'ledger': ledger, 'snapshot': self.snapshot(),
                'tax_payable_cny': self.payable_cny,
                'total_dividend_tax_cny': self.total_tax_cny}

    def snapshot(self) -> dict[str, Any]:
        if self.open_day is not None or self.last_closed_session is None:
            raise ContractError('paper tax book can snapshot only a closed session')
        action = self.action_book
        payload = {
            'record_version': 1, 'kind': 'paper_v5_domestic_individual_tax_book',
            'event_panel_generation_id': action.panel_generation_id,
            'event_panel_checksum_sha256': action.panel_checksum_sha256,
            'dividend_tax_review_binding': dict(action.tax_review_binding),
            'last_closed_session': self.last_closed_session,
            'dividend_tax_book_state': self.book.snapshot(),
            'payable_cny': self.payable_cny, 'total_tax_cny': self.total_tax_cny,
        }
        payload['checksum_sha256'] = sha256_json(payload)
        return payload
