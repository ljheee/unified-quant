"""Versioned v4 paper dividend entitlement book, independent of order fills.

The paper stage will embed this snapshot in its v2 state. A stock listing is
returned as a T+1-locked inventory delta; the caller owns cost-basis policy.
"""
from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..backtest.engine_v3 import _cent
from ..contracts.gate_contracts import sha256_json
from ..errors import ContractError

_HASH = re.compile(r'^[0-9a-f]{64}$')
_FIELDS = {
    'record_version', 'kind', 'event_panel_generation_id', 'event_panel_checksum_sha256',
    'last_closed_session', 'record_shares', 'cash_receivables', 'stock_receivables',
    'checksum_sha256',
}
_TAX_BINDING_FIELDS = (
    'account_class', 'review_version', 'review_sha256',
    'event_panel_generation_id', 'event_panel_checksum_sha256',
)


def _review_amount(value: Any) -> float | None:
    if type(value) not in {int, float}:
        return None
    try:
        amount = float(value)
    except OverflowError:
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


class PaperCorporateActionBook:
    """Carry record-date entitlements and nonspendable claims across sessions.

    Call ``open_session`` before orders and ``close_session`` after fills.
    Persist only a closed snapshot; it can cross fold boundaries unchanged.
    The bound action panel is validated by ``normalize_action_events`` before
    this book is constructed, and its generation/checksum remain bound here.
    Independent review of that panel belongs to the publishing chain.
    """

    def __init__(self, schedule: Mapping[str, Any], trading_dates: list[str], *, panel_generation_id: str,
                 panel_checksum_sha256: str, snapshot: Mapping[str, Any] | None = None,
                 tax_review: Mapping[str, Any] | None = None) -> None:
        if (not isinstance(panel_generation_id, str) or not _HASH.fullmatch(panel_generation_id)
                or not isinstance(panel_checksum_sha256, str)
                or not _HASH.fullmatch(panel_checksum_sha256)):
            raise ContractError('paper action book requires a bound v4 event panel')
        if (not isinstance(schedule, Mapping)
                or not {'dividend_events', 'record_events', 'ex_events', 'pay_events',
                        'listing_events'} <= set(schedule)):
            raise ContractError('paper action book requires a normalized event schedule')
        self.schedule = schedule
        if not trading_dates or trading_dates != sorted(set(trading_dates)):
            raise ContractError('paper action book requires an ordered governed calendar')
        self.trading_dates = list(trading_dates)
        self.events = {event['event_id']: event for event in schedule['dividend_events']}
        self.tax_review: dict[str, Any] | None = None
        self.tax_review_binding: dict[str, Any] | None = None
        if tax_review is not None:
            if not isinstance(tax_review, Mapping):
                raise ContractError('paper tax review must be a reviewed mapping')
            reviewed = tax_review.get('events')
            if (tax_review.get('account_class') != 'domestic_individual_ordinary_a_share'
                    or tax_review.get('review_version') != 1
                    or not isinstance(tax_review.get('review_sha256'), str)
                    or not _HASH.fullmatch(tax_review['review_sha256'])
                    or tax_review.get('event_panel_generation_id') != panel_generation_id
                    or tax_review.get('event_panel_checksum_sha256') != panel_checksum_sha256
                    or not isinstance(reviewed, Mapping)
                    or set(reviewed) != set(self.events)):
                raise ContractError('paper tax review differs from its event panel')
            for event_id, event in self.events.items():
                decision = reviewed[event_id]
                if (not isinstance(decision, Mapping)
                        or any(decision.get(key) != event[key]
                               for key in ('event_id', 'instrument', 'record_date', 'ex_date'))):
                    raise ContractError('paper tax review event differs from its panel')
                gross = _review_amount(decision.get('gross_cash_per_share'))
                bonus = _review_amount(decision.get('bonus_shares_per_share'))
                face = _review_amount(decision.get('bonus_face_value_cny'))
                panel_cash = _review_amount(event['cash_div_after_tax'])
                panel_stock = _review_amount(event['stock_div_per_share'])
                if (None in {gross, bonus, face, panel_cash, panel_stock}
                        or gross + 1e-12 < panel_cash
                        or bonus > panel_stock + 1e-12
                        or (bonus > 0) != (face > 0)):
                    raise ContractError('paper tax review income differs from its panel')
            self.tax_review = copy.deepcopy(dict(tax_review))
            self.tax_review_binding = {key: self.tax_review.get(key) for key in _TAX_BINDING_FIELDS}
        self.panel_generation_id = panel_generation_id
        self.panel_checksum_sha256 = panel_checksum_sha256
        self.last_closed_session: str | None = None
        self.open_day: str | None = None
        self.record_shares: dict[str, int] = {}
        self.cash_receivables: dict[str, float] = {}
        self.stock_receivables: dict[str, int] = {}
        if snapshot is not None:
            self._restore(snapshot)

    @classmethod
    def from_bound_panels(
        cls, root: Path | str, *, action_generation_id: str, action_checksum_sha256: str,
        calendar_generation_id: str, calendar_checksum_sha256: str,
        start_date: str, end_date: str,
        snapshot: Mapping[str, Any] | None = None,
        tax_review_path: Path | str | None = None,
    ) -> PaperCorporateActionBook:
        """Read both owning datasets before deriving a paper event schedule."""
        from ..backtest.corporate_actions import ACTION_EVENT_COLUMNS, normalize_action_events
        from ..research_chain.owning_contracts import BacktestMarketDatasetStore

        store = BacktestMarketDatasetStore(Path(root))
        calendar = store.read_frame(
            calendar_generation_id, calendar_checksum_sha256,
            dataset_type='calendar', required_columns={'date'},
        )
        trading_dates = calendar['date'].astype(str).tolist()
        events = store.read_frame(
            action_generation_id, action_checksum_sha256,
            dataset_type='corporate_action_events', required_columns=set(ACTION_EVENT_COLUMNS),
        )
        event_manifest = store.read_manifest_by(
            action_generation_id, dataset_type='corporate_action_events',
        )
        if (event_manifest['dataset_version'] in {'6.0.0', '7.0.0'}) != (tax_review_path is not None):
            raise ContractError('paper v5 event panel requires its issuer tax review')
        schedule = normalize_action_events(
            events, start_date=start_date, end_date=end_date, trading_dates=trading_dates,
        )
        if tax_review_path is not None:
            from ..backtest.dividend_tax_review import load_domestic_individual_tax_review

            tax_review = load_domestic_individual_tax_review(root, tax_review_path)
            schedule_ids = {
                event['event_id'] for event in schedule['dividend_events']
            }
            if not schedule_ids.issubset(tax_review['events']):
                raise ContractError('paper tax review omits an in-window event')
            tax_review = {
                **tax_review,
                'events': {
                    event_id: tax_review['events'][event_id]
                    for event_id in schedule_ids
                },
            }
        else:
            tax_review = None
        return cls(schedule, trading_dates, panel_generation_id=action_generation_id,
                   panel_checksum_sha256=action_checksum_sha256, snapshot=snapshot,
                   tax_review=tax_review)

    def _cash_rate(self, event: Mapping[str, Any]) -> float:
        return (self.tax_review['events'][event['event_id']]['gross_cash_per_share']
                if self.tax_review is not None else event['cash_div_after_tax'])

    def _restore(self, snapshot: Mapping[str, Any]) -> None:
        tax_aware = self.tax_review is not None
        if (not isinstance(snapshot, Mapping)
                or set(snapshot) != (_FIELDS | {'dividend_tax_review_binding'} if tax_aware else _FIELDS)
                or snapshot.get('record_version') != (2 if tax_aware else 1)
                or snapshot.get('kind') != ('paper_v5_action_book' if tax_aware else 'paper_v4_action_book')
                or snapshot.get('event_panel_generation_id') != self.panel_generation_id
                or snapshot.get('event_panel_checksum_sha256') != self.panel_checksum_sha256
                or (tax_aware and snapshot.get('dividend_tax_review_binding')
                    != self.tax_review_binding)):
            raise ContractError('paper action book snapshot version or panel binding mismatch')
        payload = {key: value for key, value in snapshot.items() if key != 'checksum_sha256'}
        try:
            expected = sha256_json(payload)
        except (TypeError, ValueError) as exc:
            raise ContractError('paper action book snapshot is malformed') from exc
        if snapshot['checksum_sha256'] != expected:
            raise ContractError('paper action book snapshot checksum mismatch')
        day = snapshot['last_closed_session']
        maps = [snapshot[key] for key in ('record_shares', 'cash_receivables', 'stock_receivables')]
        if (not isinstance(day, str) or day not in self.trading_dates
                or not all(isinstance(value, dict) for value in maps)):
            raise ContractError('paper action book snapshot has invalid state')
        for name, values in zip(('record_shares', 'cash_receivables', 'stock_receivables'), maps):
            for event_id, value in values.items():
                event = self.events.get(event_id)
                if event is None or event['record_date'] > day:
                    raise ContractError('paper action book snapshot has unknown or future entitlement')
                if name == 'record_shares':
                    valid = type(value) is int and value >= 0
                elif name == 'stock_receivables':
                    valid = (type(value) is int and value > 0 and event['ex_date'] <= day
                             and event['div_listdate'] is not None)
                else:
                    valid = (type(value) in {int, float} and math.isfinite(value)
                             and value > 0 and event['ex_date'] <= day
                             and event['pay_date'] is not None)
                if not valid:
                    raise ContractError(f'paper action book snapshot has invalid {name}')
        if any(event['record_date'] <= day and event_id not in maps[0]
               for event_id, event in self.events.items()):
            raise ContractError('paper action book snapshot omits recorded entitlement')
        due_cash = {event['event_id']: session for session, events in
                    self.schedule['pay_events'].items() for event in events}
        due_stock = {event['event_id']: session for session, events in
                     self.schedule['listing_events'].items() for event in events}
        expected_cash, expected_stock = {}, {}
        for event_id, event in self.events.items():
            if event['ex_date'] > day:
                continue
            shares = maps[0][event_id]
            cash = _cent(shares * self._cash_rate(event))
            raw_stock = shares * event['stock_div_per_share']
            whole_stock = round(raw_stock)
            if abs(raw_stock - whole_stock) > 1e-9:
                raise ContractError('paper action book snapshot has fractional stock entitlement')
            if cash and (event_id not in due_cash or due_cash[event_id] > day):
                expected_cash[event_id] = cash
            if whole_stock and (event_id not in due_stock or due_stock[event_id] > day):
                expected_stock[event_id] = int(whole_stock)
        if maps[1] != expected_cash or maps[2] != expected_stock:
            raise ContractError('paper action book snapshot claims do not reconcile with event schedule')
        self.last_closed_session = day
        self.record_shares = dict(maps[0])
        self.cash_receivables = dict(maps[1])
        self.stock_receivables = dict(maps[2])

    def open_session(self, day: str) -> dict[str, Any]:
        next_index = (0 if self.last_closed_session is None else
                      self.trading_dates.index(self.last_closed_session) + 1)
        if (self.open_day is not None or next_index >= len(self.trading_dates)
                or day != self.trading_dates[next_index]):
            raise ContractError('paper action book sessions must follow the governed calendar')
        ledger = []
        cash_delta = 0.0
        listed: dict[str, int] = {}
        cash_receivables = dict(self.cash_receivables)
        stock_receivables = dict(self.stock_receivables)
        for event in self.schedule['ex_events'].get(day, []):
            event_id = event['event_id']
            if event_id not in self.record_shares:
                raise ContractError('paper dividend ex date has no record-date entitlement')
            shares = self.record_shares[event_id]
            cash = _cent(shares * self._cash_rate(event))
            raw_stock = shares * event['stock_div_per_share']
            whole_stock = round(raw_stock)
            if abs(raw_stock - whole_stock) > 1e-9:
                raise ContractError('paper dividend stock entitlement is not whole shares')
            if cash:
                cash_receivables[event_id] = cash
            if whole_stock:
                stock_receivables[event_id] = int(whole_stock)
            ledger.append({'date': day, 'event_id': event_id, 'instrument': event['instrument'],
                           'event': 'ex_date_receivable', 'eligible_record_shares': shares,
                           'cash_receivable_cny': cash,
                           'stock_receivable_shares': int(whole_stock),
                           'available_cash_delta_cny': 0.0})
        for event in self.schedule['pay_events'].get(day, []):
            event_id = event['event_id']
            cash = cash_receivables.pop(event_id, 0.0)
            if cash:
                cash_delta += cash
                ledger.append({'date': day, 'event_id': event_id, 'instrument': event['instrument'],
                               'event': 'cash_paid',
                               'eligible_record_shares': self.record_shares[event_id],
                               'cash_receivable_cny': cash, 'stock_receivable_shares': 0,
                               'available_cash_delta_cny': cash})
        for event in self.schedule['listing_events'].get(day, []):
            event_id = event['event_id']
            shares = stock_receivables.pop(event_id, 0)
            if shares:
                name = event['instrument']
                listed[name] = listed.get(name, 0) + shares
                ledger.append({'date': day, 'event_id': event_id, 'instrument': name,
                               'event': 'shares_listed_t1_locked',
                               'eligible_record_shares': self.record_shares[event_id],
                               'cash_receivable_cny': 0.0, 'stock_receivable_shares': shares,
                               'available_cash_delta_cny': 0.0})
        self.cash_receivables = cash_receivables
        self.stock_receivables = stock_receivables
        self.open_day = day
        return {'cash_available_delta_cny': cash_delta,
                'listed_t1_locked_shares': listed, 'ledger': ledger,
                'pending_cash_receivable_cny': sum(cash_receivables.values()),
                'pending_stock_receivable_shares': sum(stock_receivables.values())}

    def open_portfolio_session(
        self, day: str, holdings: Sequence[Mapping[str, Any]], available_cash_cny: float,
    ) -> dict[str, Any]:
        """Apply due settlements to spendable cash and day-open inventory.

        Prior-day buy locks expire at the next governed session. Bonus shares
        have zero incremental acquisition cost; their listing dilutes the
        average cost of any current holding and remains locked for this day.
        Validation precedes ``open_session`` so malformed input cannot advance
        the book. Callers discard an open book if later order processing fails.
        """
        if isinstance(available_cash_cny, bool) or not isinstance(available_cash_cny, (int, float)):
            raise ContractError('paper available cash must be finite and nonnegative')
        try:
            cash_before = float(available_cash_cny)
        except OverflowError as exc:
            raise ContractError('paper available cash must be finite and nonnegative') from exc
        if not math.isfinite(cash_before) or cash_before < 0:
            raise ContractError('paper available cash must be finite and nonnegative')
        if not isinstance(holdings, Sequence) or isinstance(holdings, (str, bytes)):
            raise ContractError('paper holdings must be an ordered sequence')
        prepared: dict[str, dict[str, Any]] = {}
        for item in holdings:
            if not isinstance(item, Mapping):
                raise ContractError('paper holding must be a mapping')
            name = item.get('instrument')
            quantity = item.get('quantity')
            locked = item.get('buy_locked_quantity')
            sellable = item.get('sellable_quantity')
            cost = item.get('average_cost')
            if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', name)
                    or name in prepared
                    or type(quantity) is not int or quantity < 0
                    or type(locked) is not int or locked < 0 or locked > quantity
                    or type(sellable) is not int or sellable != quantity - locked
                    or isinstance(cost, bool) or not isinstance(cost, (int, float))):
                raise ContractError('paper holdings do not reconcile before action settlement')
            try:
                average_cost = float(cost)
            except OverflowError as exc:
                raise ContractError('paper holding average cost is non-finite') from exc
            if not math.isfinite(average_cost) or average_cost < 0:
                raise ContractError('paper holding average cost is non-finite')
            prepared[name] = {
                'instrument': name, 'quantity': quantity, 'average_cost': average_cost,
                'buy_locked_quantity': locked, 'sellable_quantity': sellable,
            }
        unlock_prior_day = self.last_closed_session is not None
        prior_cash_claims = dict(self.cash_receivables)
        prior_stock_claims = dict(self.stock_receivables)
        prior_open_day = self.open_day
        try:
            effects = self.open_session(day)
            cash = cash_before + effects['cash_available_delta_cny']
            if not math.isfinite(cash):
                raise ContractError('paper cash settlement is non-finite')
            for holding in prepared.values():
                if unlock_prior_day:
                    holding['buy_locked_quantity'] = 0
                holding['sellable_quantity'] = (
                    holding['quantity'] - holding['buy_locked_quantity']
                )
            for name, shares in effects['listed_t1_locked_shares'].items():
                holding = prepared.setdefault(name, {
                    'instrument': name, 'quantity': 0, 'average_cost': 0.0,
                    'buy_locked_quantity': 0, 'sellable_quantity': 0,
                })
                old_quantity = holding['quantity']
                new_quantity = old_quantity + shares
                average_cost = holding['average_cost'] * old_quantity / new_quantity
                if not math.isfinite(average_cost):
                    raise ContractError('paper stock listing creates non-finite average cost')
                holding['average_cost'] = average_cost
                holding['quantity'] = new_quantity
                holding['buy_locked_quantity'] += shares
                holding['sellable_quantity'] = new_quantity - holding['buy_locked_quantity']
            return {
                'available_cash_cny': cash,
                'holdings': [prepared[name] for name in sorted(prepared)
                             if prepared[name]['quantity'] > 0],
                'effects': effects,
            }
        except Exception:
            self.cash_receivables = prior_cash_claims
            self.stock_receivables = prior_stock_claims
            self.open_day = prior_open_day
            raise

    def close_session(self, day: str, holdings: Mapping[str, int]) -> dict[str, Any]:
        if self.open_day != day:
            raise ContractError('paper action book close does not match its open session')
        ledger = []
        records = dict(self.record_shares)
        for event in self.schedule['record_events'].get(day, []):
            shares = holdings.get(event['instrument'], 0)
            if type(shares) is not int or shares < 0:
                raise ContractError('paper record-date holding must be nonnegative whole shares')
            records[event['event_id']] = shares
            ledger.append({'date': day, 'event_id': event['event_id'],
                           'instrument': event['instrument'],
                           'event': 'record_date_entitlement_locked',
                           'eligible_record_shares': shares,
                           'cash_receivable_cny': 0.0, 'stock_receivable_shares': 0,
                           'available_cash_delta_cny': 0.0})
        self.record_shares = records
        self.last_closed_session = day
        self.open_day = None
        return {'ledger': ledger, 'snapshot': self.snapshot()}

    def snapshot(self) -> dict[str, Any]:
        if self.open_day is not None or self.last_closed_session is None:
            raise ContractError('paper action book can snapshot only a closed session')
        payload = {
            'record_version': 2 if self.tax_review is not None else 1,
            'kind': 'paper_v5_action_book' if self.tax_review is not None else 'paper_v4_action_book',
            'event_panel_generation_id': self.panel_generation_id,
            'event_panel_checksum_sha256': self.panel_checksum_sha256,
            'last_closed_session': self.last_closed_session,
            'record_shares': dict(sorted(self.record_shares.items())),
            'cash_receivables': dict(sorted(self.cash_receivables.items())),
            'stock_receivables': dict(sorted(self.stock_receivables.items())),
        }
        if self.tax_review_binding is not None:
            payload['dividend_tax_review_binding'] = dict(self.tax_review_binding)
        payload['checksum_sha256'] = sha256_json(payload)
        return payload

    def expected_closed_ledger(self) -> list[dict[str, Any]]:
        """Recompute the last session's complete action ledger from its closed claims."""
        if self.open_day is not None or self.last_closed_session is None:
            raise ContractError('paper action ledger requires a closed session')
        day = self.last_closed_session
        ledger: list[dict[str, Any]] = []
        for event in self.schedule['ex_events'].get(day, []):
            shares = self.record_shares[event['event_id']]
            ledger.append({
                'date': day, 'event_id': event['event_id'], 'instrument': event['instrument'],
                'event': 'ex_date_receivable', 'eligible_record_shares': shares,
                'cash_receivable_cny': _cent(shares * self._cash_rate(event)),
                'stock_receivable_shares': round(shares * event['stock_div_per_share']),
                'available_cash_delta_cny': 0.0,
            })
        for event in self.schedule['pay_events'].get(day, []):
            shares = self.record_shares[event['event_id']]
            cash = _cent(shares * self._cash_rate(event))
            if cash:
                ledger.append({
                    'date': day, 'event_id': event['event_id'], 'instrument': event['instrument'],
                    'event': 'cash_paid', 'eligible_record_shares': shares,
                    'cash_receivable_cny': cash, 'stock_receivable_shares': 0,
                    'available_cash_delta_cny': cash,
                })
        for event in self.schedule['listing_events'].get(day, []):
            shares = self.record_shares[event['event_id']]
            listed_shares = round(shares * event['stock_div_per_share'])
            if listed_shares:
                ledger.append({
                    'date': day, 'event_id': event['event_id'], 'instrument': event['instrument'],
                    'event': 'shares_listed_t1_locked', 'eligible_record_shares': shares,
                    'cash_receivable_cny': 0.0, 'stock_receivable_shares': listed_shares,
                    'available_cash_delta_cny': 0.0,
                })
        for event in self.schedule['record_events'].get(day, []):
            ledger.append({
                'date': day, 'event_id': event['event_id'], 'instrument': event['instrument'],
                'event': 'record_date_entitlement_locked',
                'eligible_record_shares': self.record_shares[event['event_id']],
                'cash_receivable_cny': 0.0, 'stock_receivable_shares': 0,
                'available_cash_delta_cny': 0.0,
            })
        return ledger
