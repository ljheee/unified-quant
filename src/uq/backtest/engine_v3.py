"""Chronological raw-price T+1 replay with explicit liquidity and cost budgets."""
from __future__ import annotations

import math
import uuid
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from ..contracts.gate_contracts import sha256_json
from ..contracts.model_layer import ModelContractLoader
from ..errors import ContractError
from ..risk.contracts import ORDER_GATE_EXECUTABLE_ACTIONS
from .corporate_actions import normalize_action_events
from .execution_facts import execution_facts_fingerprint, normalize_execution_facts
from .dividend_tax import DomesticIndividualDividendTaxBook

_FILL_COLUMNS = [
    'date', 'instrument', 'side', 'target_shares', 'filled_shares',
    'gross_execution_price', 'net_execution_price', 'commission_fee', 'stamp_duty_fee', 'status',
    'decision_date', 'unfilled_shares', 'liquidity_cap_shares', 'impact_bps',
    'slippage_cost', 'impact_cost', 'constraint_reasons', 'limit_reference_price', 'reference_adjustment_bps',
]


def _cent(value: float) -> float:
    if not math.isfinite(value):
        raise ContractError('execution fee arithmetic is not finite')
    with localcontext() as context:
        context.prec = 400
        return float(Decimal(str(value)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP))


def execution_costs(config: dict, *, side: str, shares: int, open_price: float, previous_volume: float) -> dict:
    if side not in {'buy', 'sell'} or type(shares) is not int or shares < 0:
        raise ContractError('invalid execution cost order')
    if shares == 0:
        return {'net_price': open_price, 'commission': 0., 'stamp_duty': 0., 'impact_bps': 0.,
                'slippage_cost': 0., 'impact_cost': 0., 'cash_value': 0.}
    if not math.isfinite(open_price) or open_price <= 0 or not math.isfinite(previous_volume) or previous_volume <= 0:
        raise ContractError('filled execution requires positive price and prior-session volume')
    model = config['cost_model']
    participation = shares / previous_volume
    impact = model['impact_model']
    measure = math.sqrt(participation) if impact['type'] == 'square_root' else participation
    impact_bps = min(impact['maximum_bps'], impact['coefficient_bps'] * measure)
    slippage = model['slippage_bps'] / 10000
    impact_rate = impact_bps / 10000
    net_price = open_price * (1 + (slippage + impact_rate) * (1 if side == 'buy' else -1))
    notional = shares * net_price
    if not math.isfinite(notional) or net_price <= 0:
        raise ContractError('execution price/notional arithmetic is invalid')
    commission = _cent(max(model['minimum_commission_cny'], notional * model['commission_bps'] / 10000))
    stamp = _cent(notional * model['stamp_duty_bps'] / 10000) if side == 'sell' else 0.
    return {'net_price': net_price, 'commission': commission, 'stamp_duty': stamp,
            'impact_bps': impact_bps, 'slippage_cost': shares * open_price * slippage,
            'impact_cost': shares * open_price * impact_rate,
            'cash_value': notional + commission if side == 'buy' else notional - commission - stamp}


def _floor(value: float, lot: int) -> int:
    if not math.isfinite(value) or value < 0 or value > np.iinfo(np.int64).max:
        raise ContractError('execution share arithmetic is invalid')
    return int(value // lot) * lot


def _bounded_quantity(maximum: int, lot: int, allowed: Callable[[int], bool]) -> int:
    low, high = 0, maximum // lot
    while low < high:
        middle = (low + high + 1) // 2
        if allowed(middle * lot):
            low = middle
        else:
            high = middle - 1
    return low * lot


def run_v3(
    *, config: dict, portfolio_definition: dict, weight_partitions: dict[str, pd.DataFrame],
    price_panel: pd.DataFrame, execution_facts: pd.DataFrame | None,
    suspension_dates: set[tuple[str, str]] | None = None,
    corporate_action_instruments: set[str] | None = None,
    risk_gate: Callable[[dict, dict], dict] | None = None,
    terminal_liquidation: bool = False,
    scheduled_decision_dates: set[str] | None = None,
) -> tuple[dict, dict[str, pd.DataFrame]]:
    return _run_versioned(
        contract_version=3, config=config, portfolio_definition=portfolio_definition,
        weight_partitions=weight_partitions, price_panel=price_panel,
        execution_facts=execution_facts, suspension_dates=suspension_dates,
        corporate_action_instruments=corporate_action_instruments,
        corporate_action_events=None, tax_review=None, risk_gate=risk_gate,
        terminal_liquidation=terminal_liquidation,
        scheduled_decision_dates=scheduled_decision_dates,
    )


def run_v4(
    *, config: dict, portfolio_definition: dict, weight_partitions: dict[str, pd.DataFrame],
    price_panel: pd.DataFrame, execution_facts: pd.DataFrame | None,
    corporate_action_events: pd.DataFrame,
    suspension_dates: set[tuple[str, str]] | None = None,
    risk_gate: Callable[[dict, dict], dict] | None = None,
    terminal_liquidation: bool = False,
    scheduled_decision_dates: set[str] | None = None,
) -> tuple[dict, dict[str, pd.DataFrame]]:
    return _run_versioned(
        contract_version=4, config=config, portfolio_definition=portfolio_definition,
        weight_partitions=weight_partitions, price_panel=price_panel,
        execution_facts=execution_facts, suspension_dates=suspension_dates,
        corporate_action_instruments=None, corporate_action_events=corporate_action_events,
        tax_review=None, risk_gate=risk_gate, terminal_liquidation=terminal_liquidation,
        scheduled_decision_dates=scheduled_decision_dates,
    )


def run_v5(
    *, config: dict, portfolio_definition: dict, weight_partitions: dict[str, pd.DataFrame],
    price_panel: pd.DataFrame, execution_facts: pd.DataFrame | None,
    corporate_action_events: pd.DataFrame,
    tax_review_path: Path | str, market_root: Path | str,
    suspension_dates: set[tuple[str, str]] | None = None,
    risk_gate: Callable[[dict, dict], dict] | None = None,
    terminal_liquidation: bool = False,
    scheduled_decision_dates: set[str] | None = None,
) -> tuple[dict, dict[str, pd.DataFrame]]:
    from .dividend_tax_review import load_domestic_individual_tax_review
    tax_review = load_domestic_individual_tax_review(market_root, tax_review_path)
    return _run_versioned(
        contract_version=5, config=config, portfolio_definition=portfolio_definition,
        weight_partitions=weight_partitions, price_panel=price_panel,
        execution_facts=execution_facts, suspension_dates=suspension_dates,
        corporate_action_instruments=None, corporate_action_events=corporate_action_events,
        tax_review=tax_review, risk_gate=risk_gate,
        terminal_liquidation=terminal_liquidation,
        scheduled_decision_dates=scheduled_decision_dates,
    )


def _run_versioned(
    *, contract_version: int, config: dict, portfolio_definition: dict,
    weight_partitions: dict[str, pd.DataFrame], price_panel: pd.DataFrame,
    execution_facts: pd.DataFrame | None,
    suspension_dates: set[tuple[str, str]] | None,
    corporate_action_instruments: set[str] | None,
    corporate_action_events: pd.DataFrame | None,
    tax_review: dict[str, Any] | None,
    risk_gate: Callable[[dict, dict], dict] | None,
    terminal_liquidation: bool,
    scheduled_decision_dates: set[str] | None,
) -> tuple[dict, dict[str, pd.DataFrame]]:
    ModelContractLoader.validate(f'backtest_config_v{contract_version}', config)
    if config.get('contract_version') != contract_version:
        raise ContractError('backtest engine and config versions differ')
    action_schedule = None
    if contract_version in {4, 5}:
        if corporate_action_events is None or corporate_action_instruments:
            raise ContractError('v4 requires a reviewed corporate-action event panel')
        from ..research_chain.owning_contracts import BacktestMarketDatasetStore
        from .corporate_actions import ACTION_EVENT_COLUMNS
        if (not isinstance(corporate_action_events, pd.DataFrame)
                or corporate_action_events.columns.tolist() != ACTION_EVENT_COLUMNS):
            raise ContractError('v4 corporate-action event panel has an invalid schema')
        binding = config['corporate_action_binding']
        if not any(
            BacktestMarketDatasetStore._generation_identity(
                corporate_action_events, dataset_type='corporate_action_events',
                window_start=config['start_date'], window_end=config['end_date'],
                dataset_version=version,
            ) == binding['dataset_generation_id']
            for version in (('1.0.0', '2.0.0', '3.0.0', '4.0.0', '5.0.0')
                            if contract_version == 4 else ('6.0.0', '7.0.0'))
        ):
            raise ContractError('v4 corporate-action event panel differs from config binding')
    elif corporate_action_events is not None:
        raise ContractError('corporate-action event accounting requires a v4/v5 backtest config')
    if contract_version == 5:
        if not isinstance(tax_review, dict):
            raise ContractError('v5 requires a bound domestic-individual tax review')
        expected_tax_binding = config['dividend_tax_review_binding']
        actual_tax_binding = {key: tax_review.get(key) for key in expected_tax_binding}
        if (actual_tax_binding != expected_tax_binding
                or tax_review.get('account_class') !=
                config['dividend_tax_account_model']['account_class']):
            raise ContractError('v5 tax review differs from config binding')
    elif tax_review is not None:
        raise ContractError('domestic-individual tax review requires a v5 config')
    if type(terminal_liquidation) is not bool:
        raise ContractError('terminal_liquidation must be a boolean')
    costs = config['cost_model']
    if costs['slippage_bps'] + costs['impact_model']['maximum_bps'] >= 10000:
        raise ContractError('slippage plus maximum impact must remain below 10000 bps')
    if execution_facts is None:
        raise ContractError('v3 requires bound execution facts')
    facts = normalize_execution_facts(execution_facts)
    if execution_facts_fingerprint(facts) != config['execution_facts_binding']['logical_checksum_sha256']:
        raise ContractError('execution facts do not match the bound logical checksum')
    facts = facts.set_index(['date', 'instrument'])
    if (not isinstance(price_panel.index, pd.MultiIndex) or list(price_panel.index.names) != ['date', 'instrument']
            or price_panel.index.duplicated().any() or not {'open', 'close', 'volume'} <= set(price_panel)):
        raise ContractError('v3 needs unique (date,instrument) raw open/close/volume prices')
    dates = sorted(set(price_panel.index.get_level_values('date')))
    if (not dates or dates[0] != config['start_date'] or dates[-1] != config['end_date']
            or any(not isinstance(day, str) or not config['start_date'] <= day <= config['end_date'] for day in dates)):
        raise ContractError('v3 price calendar must exactly cover the configured window')
    if terminal_liquidation and len(dates) < 2:
        raise ContractError('terminal liquidation requires a prior session for T+1 execution')
    fact_dates = set(facts.index.get_level_values('date'))
    if not set(dates).issubset(fact_dates):
        raise ContractError('v3 execution facts omit governed sessions')
    if not weight_partitions or not set(weight_partitions) <= set(dates):
        raise ContractError('v3 decisions must be nonempty and inside the price calendar')
    if contract_version in {4, 5}:
        action_schedule = normalize_action_events(
            corporate_action_events,
            start_date=config['start_date'], end_date=config['end_date'],
            trading_dates=dates,
        )
    unsupported_action_instruments = (
        action_schedule['excluded_instruments'] if action_schedule is not None else set()
    )
    risk = config['risk_constraints']
    drawdown_stop = risk.get('max_drawdown_stop')
    volatility_target = risk.get('volatility_target')
    if volatility_target is not None:
        lookback = volatility_target['lookback_sessions']
        min_history = volatility_target['min_history_sessions']
        target_volatility = float(volatility_target['target_annualized'])
        if min_history > lookback:
            raise ContractError('volatility target min_history_sessions cannot exceed lookback_sessions')
        if not math.isfinite(target_volatility) or target_volatility <= 0:
            raise ContractError('volatility target must be finite and positive')
    for day, frame in weight_partitions.items():
        if not {'instrument', 'weight'} <= set(frame) or frame['instrument'].duplicated().any():
            raise ContractError('invalid v3 target-weight keys')
        values = frame['weight'].to_numpy(dtype=float)
        if not np.isfinite(values).all() or (values < 0).any() or values.sum() > 1 + 1e-10:
            raise ContractError('v3 target weights must be finite, nonnegative and sum to at most one')
        excluded = (corporate_action_instruments or set()) | unsupported_action_instruments
        if set(frame['instrument']) & excluded:
            raise ContractError('unsupported corporate-action instruments must remain excluded for the window')
    execution = config['execution_model']
    first_decision = min(dates.index(day) for day in weight_partitions)
    if scheduled_decision_dates is not None:
        if (not isinstance(scheduled_decision_dates, set) or not scheduled_decision_dates
                or not scheduled_decision_dates <= set(weight_partitions)):
            raise ContractError('scheduled decisions must be a nonempty subset of reviewed targets')
    holdings: dict[str, int] = {}
    last_close: dict[str, float] = {}
    cash = float(config['initial_capital'])
    previous_nav = cash
    peak_nav = cash
    completed_returns: list[float] = []
    drawdown_stop_active = False
    fills, equity, daily = [], [], []
    action_ledger: list[dict[str, Any]] = []
    tax_book = DomesticIndividualDividendTaxBook() if contract_version == 5 else None
    tax_payable = 0.0
    total_tax = 0.0
    tax_ledger: list[dict[str, Any]] = []
    record_shares: dict[str, int] = {}
    cash_receivables: dict[str, float] = {}
    stock_receivables: dict[str, int] = {}
    action_by_id = ({event['event_id']: event for event in action_schedule['dividend_events']}
                    if action_schedule is not None else {})
    if action_schedule is not None:
        coverage_entries = [
            ('dividend_coverage', 'dividend_source_coverage'),
            ('rights_issue_coverage', 'rights_issue_exclusion_coverage'),
        ]
        if action_schedule['special_action_coverage'] is not None:
            coverage_entries.append(('special_action_coverage', 'special_action_exclusion_coverage'))
        if action_schedule['dividend_resolution_coverage'] is not None:
            coverage_entries.append(('dividend_resolution_coverage', 'same_day_dividend_resolution_coverage'))
        if action_schedule['pure_share_cash_coverage'] is not None:
            coverage_entries.append(('pure_share_cash_coverage', 'pure_share_zero_cash_coverage'))
        for coverage_key, ledger_event in coverage_entries:
            coverage = action_schedule[coverage_key]
            action_ledger.append({
                'date': config['start_date'], 'event_id': coverage['event_id'],
                'instrument': coverage['instrument'], 'event': ledger_event,
                'eligible_record_shares': 0, 'cash_receivable_cny': 0.0,
                'stock_receivable_shares': 0, 'available_cash_delta_cny': 0.0,
            })

    def fact(day: str, instrument: str) -> pd.Series:
        if (day, instrument) not in facts.index:
            raise ContractError(f'missing execution facts for {day}/{instrument}')
        return facts.loc[(day, instrument)]

    def market_price(day: str, instrument: str, column: str) -> float | None:
        if (day, instrument) not in price_panel.index:
            return None
        value = float(price_panel.loc[(day, instrument), column])
        return value if math.isfinite(value) and value > 0 else None

    def position_values(day: str, column: str) -> dict[str, float]:
        values = {}
        for instrument, shares in holdings.items():
            price = market_price(day, instrument, column)
            if price is None:
                rules = fact(day, instrument)
                action_ex_date = (
                    action_schedule is not None
                    and any(event['instrument'] == instrument
                            for event in action_schedule['ex_events'].get(day, []))
                )
                if bool(rules['suspended']) and action_ex_date:
                    price = float(rules['limit_reference_price'])
                elif not rules['suspended'] or instrument not in last_close:
                    raise ContractError(f'no usable {column} for held instrument {instrument} on {day}')
                else:
                    price = last_close[instrument]
            values[instrument] = shares * price
        return values

    def share_receivable_values(day: str, column: str) -> dict[str, float]:
        values: dict[str, float] = {}
        for event_id, shares in stock_receivables.items():
            event = action_by_id[event_id]
            instrument = event['instrument']
            price = market_price(day, instrument, column)
            if price is None:
                rules = fact(day, instrument)
                if not rules['suspended']:
                    raise ContractError(
                        f'no usable {column} for dividend share receivable {instrument} on {day}'
                    )
                if day == event['ex_date'] or instrument not in last_close:
                    price = float(rules['limit_reference_price'])
                else:
                    price = last_close[instrument]
            values[instrument] = values.get(instrument, 0.0) + shares * price
        return values

    def total_cash_receivable() -> float:
        return float(sum(cash_receivables.values()))

    for index, day in enumerate(dates):
        if tax_book is not None and tax_payable:
            if cash + 1e-9 < tax_payable:
                raise ContractError('v5 account cannot debit prior-session dividend tax')
            cash -= tax_payable
            tax_ledger.append({
                'date': day, 'instrument': '', 'event': 'prior_session_tax_debit',
                'tax_cny': 0.0, 'cash_delta_cny': -tax_payable,
                'payable_after_cny': 0.0,
            })
            tax_payable = 0.0
        decision_day = dates[index - 1] if index else None
        scheduled = (decision_day in scheduled_decision_dates if scheduled_decision_dates is not None
                     else decision_day in weight_partitions and
                     (index - 1 - first_decision) % execution['rebalance_every_n_sessions'] == 0)
        terminal_liquidation_due = terminal_liquidation and index == len(dates) - 1
        drawdown_stop_triggered = False
        if drawdown_stop is not None and not drawdown_stop_active:
            prior_drawdown = max(0.0, 1.0 - previous_nav / peak_nav)
            if prior_drawdown + 1e-12 >= float(drawdown_stop):
                drawdown_stop_active = True
                drawdown_stop_triggered = True
        traded = 0.
        day_start_holdings = dict(holdings)
        if action_schedule is not None:
            for event in action_schedule['ex_events'].get(day, []):
                event_id = event['event_id']
                if event_id not in record_shares:
                    raise ContractError('dividend ex date has no recorded record-date entitlement')
                eligible_shares = record_shares[event_id]
                cash_rate = (tax_review['events'][event_id]['gross_cash_per_share']
                             if tax_book is not None else event['cash_div_after_tax'])
                cash_amount = _cent(eligible_shares * cash_rate)
                raw_stock_shares = eligible_shares * event['stock_div_per_share']
                whole_stock_shares = round(raw_stock_shares)
                if abs(raw_stock_shares - whole_stock_shares) > 1e-9:
                    raise ContractError('dividend stock entitlement is not a whole number of shares')
                if cash_amount:
                    cash_receivables[event_id] = cash_amount
                if whole_stock_shares:
                    stock_receivables[event_id] = int(whole_stock_shares)
                if tax_book is not None:
                    tax_book.activate(day=day, event_id=event_id)
                action_ledger.append({
                    'date': day, 'event_id': event_id, 'instrument': event['instrument'],
                    'event': 'ex_date_receivable', 'eligible_record_shares': eligible_shares,
                    'cash_receivable_cny': cash_amount,
                    'stock_receivable_shares': int(whole_stock_shares),
                    'available_cash_delta_cny': 0.0,
                })
            for event in action_schedule['pay_events'].get(day, []):
                amount = cash_receivables.pop(event['event_id'], 0.0)
                if amount:
                    cash += amount
                    action_ledger.append({
                        'date': day, 'event_id': event['event_id'], 'instrument': event['instrument'],
                        'event': 'cash_paid', 'eligible_record_shares': record_shares[event['event_id']],
                        'cash_receivable_cny': amount, 'stock_receivable_shares': 0,
                        'available_cash_delta_cny': amount,
                    })
            for event in action_schedule['listing_events'].get(day, []):
                shares = stock_receivables.pop(event['event_id'], 0)
                if shares:
                    holdings[event['instrument']] = holdings.get(event['instrument'], 0) + shares
                    if tax_book is not None:
                        tax_book.deliver_stock(day=day, event_id=event['event_id'])
                    action_ledger.append({
                        'date': day, 'event_id': event['event_id'], 'instrument': event['instrument'],
                        'event': 'shares_listed_t1_locked',
                        'eligible_record_shares': record_shares[event['event_id']],
                        'cash_receivable_cny': 0.0, 'stock_receivable_shares': shares,
                        'available_cash_delta_cny': 0.0,
                    })
        volatility_estimate = None
        target_exposure_scale = 1.0
        if scheduled and not drawdown_stop_active and volatility_target is not None:
            history = completed_returns[-volatility_target['lookback_sessions']:]
            if len(history) >= volatility_target['min_history_sessions']:
                volatility_estimate = float(np.std(history, ddof=1) * math.sqrt(252))
                if not math.isfinite(volatility_estimate):
                    raise ContractError('trailing strategy volatility estimate is non-finite')
                if volatility_estimate > 1e-12:
                    target_exposure_scale = min(
                        1.0, float(volatility_target['target_annualized']) / volatility_estimate
                    )
        if scheduled or drawdown_stop_active or terminal_liquidation_due:
            targets = ({} if drawdown_stop_active or terminal_liquidation_due else
                       weight_partitions[decision_day].set_index('instrument')['weight'].to_dict())
            if target_exposure_scale < 1.0:
                targets = {instrument: float(weight) * target_exposure_scale
                           for instrument, weight in targets.items()}
            desired = {}
            for instrument, weight in targets.items():
                rules = fact(day, instrument)
                opening = market_price(day, instrument, 'open')
                reference = opening or float(rules['raw_previous_close'])
                desired[instrument] = _floor(float(weight) * previous_nav / reference, int(rules['buy_lot']))
            instruments = sorted(set(desired) | set(holdings))
            instruments.sort(key=lambda instrument: (desired.get(instrument, 0) >= holdings.get(instrument, 0), instrument))
            for instrument in instruments:
                current = holdings.get(instrument, 0)
                target = desired.get(instrument, 0)
                if target == current:
                    continue
                side = 'sell' if target < current else 'buy'
                requested = abs(target - current)
                rules = fact(day, instrument)
                opening = market_price(day, instrument, 'open')
                previous_volume = (float(price_panel.loc[(decision_day, instrument), 'volume'])
                                   if (decision_day, instrument) in price_panel.index else 0.)
                if not math.isfinite(previous_volume) or previous_volume < 0:
                    raise ContractError('prior-session volume must be finite and nonnegative')
                lot = int(rules['buy_lot'] if side == 'buy' else rules['sell_lot'])
                odd_liquidation = side == 'sell' and requested == current and requested % lot != 0
                raw_capacity = previous_volume * execution['volume_participation_cap'] * execution['fill_rate_multiplier']
                cap = (requested if odd_liquidation and raw_capacity >= requested
                       else _floor(raw_capacity, lot))
                reasons = []
                actual = min(requested, cap)
                if actual < requested:
                    reasons.append('participation')
                suspended = bool(rules['suspended']) or (day, instrument) in (suspension_dates or set())
                if opening is None and not suspended:
                    raise ContractError('missing raw open for a tradable execution instrument')
                if suspended:
                    reasons.append('suspended')
                    actual = 0
                if opening is not None and instrument in last_close and abs(float(rules['raw_previous_close']) - last_close[instrument]) > .011:
                    raise ContractError('execution facts raw previous close disagrees with canonical raw prices')
                if opening is not None and rules['has_price_limit']:
                    if not float(rules['limit_down']) - 1e-9 <= opening <= float(rules['limit_up']) + 1e-9:
                        raise ContractError('raw open lies outside its published price bands')
                    if (side == 'buy' and opening >= float(rules['limit_up'])) or (side == 'sell' and opening <= float(rules['limit_down'])):
                        reasons.append('limit_up' if side == 'buy' else 'limit_down')
                        actual = 0
                if side == 'sell':
                    available = day_start_holdings.get(instrument, 0)
                    if actual > available:
                        reasons.append('t1')
                    actual = min(actual, available)
                if opening is not None and actual:
                    if risk['max_turnover'] is not None:
                        budget = max(2 * risk['max_turnover'] * previous_nav - traded, 0.)
                        raw_turnover_shares = budget / opening
                        turnover_shares = (requested if odd_liquidation and raw_turnover_shares >= requested
                                           else _floor(raw_turnover_shares, lot))
                        if actual > turnover_shares:
                            reasons.append('turnover')
                            actual = min(actual, turnover_shares)
                    if risk_gate is not None and actual:
                        candidate = {'order_id': f'{decision_day}:{day}:{instrument}:{side}',
                                     'instrument': instrument, 'side': side, 'shares': actual}
                        context = {'execution_date': day, 'execution_price': opening,
                                   'previous_close': float(rules['limit_reference_price']),
                                   'decision_date_volume': previous_volume, 'holdings': dict(holdings),
                                   'cash': cash - tax_payable,
                                   'suspended': False, 'sellable_shares': day_start_holdings.get(instrument, 0),
                                   'board_lot': lot, 'slippage_bps': costs['slippage_bps'],
                                   'limit_up_price': None if not rules['has_price_limit'] else float(rules['limit_up']),
                                   'limit_down_price': None if not rules['has_price_limit'] else float(rules['limit_down'])}
                        decision = risk_gate(candidate, context)
                        if decision['action'] not in ORDER_GATE_EXECUTABLE_ACTIONS:
                            reasons.append('risk_blocked'); actual = 0
                        elif decision['action'] == 'resize':
                            allowed = [item['value'] for item in decision.get('constraints', [])
                                       if item.get('instrument') == instrument and item.get('constraint_type') == 'allowed_shares']
                            if not allowed or any(type(value) is not int or value < 0 for value in allowed):
                                raise ContractError('risk resize requires nonnegative integer allowed_shares')
                            if min(allowed) < actual:
                                reasons.append('risk_resize')
                                actual = min(actual, min(allowed))
                    if actual:
                        if not (odd_liquidation and actual == requested):
                            actual = _floor(actual, lot)
                        if rules['has_price_limit']:
                            def band_allowed(shares):
                                price = execution_costs(config, side=side, shares=shares,
                                    open_price=opening, previous_volume=previous_volume)['net_price']
                                return (float(rules['limit_down']) - 1e-9 <= price
                                        <= float(rules['limit_up']) + 1e-9)
                            if not band_allowed(int(actual)):
                                reasons.append('execution_price_band')
                                actual = _bounded_quantity(actual, lot, band_allowed)
                        if side == 'buy':
                            open_values = position_values(day, 'open')
                            share_values = share_receivable_values(day, 'open')
                            for held, value in share_values.items():
                                open_values[held] = open_values.get(held, 0.0) + value
                            open_nav = cash - tax_payable + total_cash_receivable() + sum(open_values.values())
                            industry_exposures = {}
                            if risk['max_industry_weight'] is not None:
                                for held, value in open_values.items():
                                    industry = fact(day, held)['industry']
                                    if industry is None:
                                        raise ContractError('industry cap requires classifications for every traded/held name')
                                    industry_exposures[industry] = industry_exposures.get(industry, 0.) + value
                                if rules['industry'] is None:
                                    raise ContractError('industry cap requires classifications for every traded/held name')

                            def projected(shares):
                                payment = execution_costs(config, side='buy', shares=shares,
                                    open_price=opening, previous_volume=previous_volume)['cash_value']
                                return open_nav - payment + shares * opening, cash - tax_payable - payment

                            def single_allowed(shares):
                                after_nav, _ = projected(shares)
                                exposures = dict(open_values)
                                exposures[instrument] = exposures.get(instrument, 0.0) + shares * opening
                                return all(value <= risk['max_single_weight'] * after_nav + 1e-9
                                           for value in exposures.values())

                            def industry_allowed(shares):
                                after_nav, _ = projected(shares)
                                exposures = dict(industry_exposures)
                                industry = rules['industry']
                                exposures[industry] = exposures.get(industry, 0.) + shares * opening
                                return all(value <= risk['max_industry_weight'] * after_nav + 1e-9
                                           for value in exposures.values())

                            def cash_allowed(shares):
                                after_nav, after_cash = projected(shares)
                                return after_cash + 1e-9 >= risk['cash_reserve'] * after_nav

                            constraints = [('single_name', single_allowed)]
                            if risk['max_industry_weight'] is not None:
                                constraints.append(('industry', industry_allowed))
                            constraints.append(('cash', cash_allowed))
                            for reason, allowed in constraints:
                                if not allowed(actual):
                                    reasons.append(reason)
                                    actual = _bounded_quantity(actual, lot, allowed)
                            if actual < int(rules['min_buy_shares']):
                                reasons.append('minimum_lot'); actual = 0
                quote = execution_costs(config, side=side, shares=int(actual), open_price=opening or 0.,
                                        previous_volume=previous_volume)
                if side == 'sell' and actual and cash + quote['cash_value'] < -1e-9:
                    reasons.append('cash'); actual = 0
                    quote = execution_costs(config, side=side, shares=0, open_price=opening or 0., previous_volume=previous_volume)
                if actual:
                    cash += quote['cash_value'] * (-1 if side == 'buy' else 1)
                    holdings[instrument] = current + actual * (1 if side == 'buy' else -1)
                    if holdings[instrument] == 0:
                        del holdings[instrument]
                    traded += actual * opening
                    if tax_book is not None:
                        assessment = tax_book.apply_daily_net_change(
                            day=day, instrument=instrument,
                            shares=actual * (1 if side == 'buy' else -1),
                        )
                        if assessment is not None and assessment['tax_cny']:
                            assessed = assessment['tax_cny']
                            tax_payable = _cent(tax_payable + assessed)
                            total_tax = _cent(total_tax + assessed)
                            tax_ledger.append({
                                'date': day, 'instrument': instrument,
                                'event': 'sale_day_tax_accrual', 'tax_cny': assessed,
                                'cash_delta_cny': 0.0, 'payable_after_cny': tax_payable,
                            })
                fills.append({
                    'date': day, 'instrument': instrument, 'side': side, 'target_shares': requested,
                    'filled_shares': int(actual), 'gross_execution_price': opening or 0.,
                    'net_execution_price': quote['net_price'], 'commission_fee': quote['commission'],
                    'stamp_duty_fee': quote['stamp_duty'], 'status': 'filled' if actual else 'skipped_' + (reasons[-1] if reasons else 'lot'),
                    'decision_date': decision_day, 'unfilled_shares': requested - int(actual),
                    'liquidity_cap_shares': cap, 'impact_bps': quote['impact_bps'],
                    'slippage_cost': quote['slippage_cost'], 'impact_cost': quote['impact_cost'],
                    'constraint_reasons': ','.join(reasons), 'limit_reference_price': float(rules['limit_reference_price']),
                    'reference_adjustment_bps': (float(rules['limit_reference_price']) / float(rules['raw_previous_close']) - 1) * 10000,
                })
        if action_schedule is not None:
            for event in action_schedule['record_events'].get(day, []):
                eligible_shares = int(holdings.get(event['instrument'], 0))
                record_shares[event['event_id']] = eligible_shares
                if tax_book is not None:
                    reviewed = tax_review['events'][event['event_id']]
                    bonus_raw = eligible_shares * reviewed['bonus_shares_per_share']
                    total_raw = eligible_shares * event['stock_div_per_share']
                    bonus_shares, issued_shares = round(bonus_raw), round(total_raw)
                    if (abs(bonus_raw - bonus_shares) > 1e-9
                            or abs(total_raw - issued_shares) > 1e-9
                            or bonus_shares > issued_shares):
                        raise ContractError('v5 dividend stock components require whole shares')
                    tax_book.record_entitlement(
                        day=day, ex_date=event['ex_date'], event_id=event['event_id'],
                        instrument=event['instrument'], eligible_shares=eligible_shares,
                        gross_cash_per_share=reviewed['gross_cash_per_share'],
                        bonus_shares=bonus_shares,
                        capitalization_shares=issued_shares - bonus_shares,
                        bonus_face_value_cny=(reviewed['bonus_face_value_cny']
                                              if bonus_shares else 0),
                    )
                action_ledger.append({
                    'date': day, 'event_id': event['event_id'], 'instrument': event['instrument'],
                    'event': 'record_date_entitlement_locked',
                    'eligible_record_shares': eligible_shares,
                    'cash_receivable_cny': 0.0, 'stock_receivable_shares': 0,
                    'available_cash_delta_cny': 0.0,
                })
        values = position_values(day, 'close')
        shares_values = share_receivable_values(day, 'close')
        cash_claim = total_cash_receivable()
        economic_values = dict(values)
        for instrument, value in shares_values.items():
            economic_values[instrument] = economic_values.get(instrument, 0.0) + value
        if tax_book is not None:
            for instrument in set(holdings) | {row['instrument'] for row in tax_book.snapshot()['lots']}:
                if tax_book.shares(instrument) != holdings.get(instrument, 0):
                    raise ContractError('v5 tax lots and backtest holdings disagree')
        spendable_cash = cash - tax_payable
        nav = spendable_cash + cash_claim + sum(economic_values.values())
        if not math.isfinite(nav) or nav <= 0 or spendable_cash < -1e-9:
            raise ContractError(f'v{contract_version} portfolio is insolvent or has non-finite accounting')
        industries = {}
        for instrument, value in economic_values.items():
            industry = fact(day, instrument)['industry']
            if risk['max_industry_weight'] is not None and industry is None:
                raise ContractError('industry cap requires classifications for every traded/held name')
            if industry is not None:
                industries[industry] = industries.get(industry, 0.) + value
        breach = (any(value / nav > risk['max_single_weight'] + 1e-10 for value in economic_values.values())
                  or (risk['max_industry_weight'] is not None and any(value / nav > risk['max_industry_weight'] + 1e-10 for value in industries.values()))
                  or spendable_cash / nav + 1e-10 < risk['cash_reserve'])
        equity_row = {'date': day, 'portfolio_value': nav, 'cash': cash,
                      'holdings_value': sum(values.values())}
        if contract_version in {4, 5}:
            equity_row.update({
                'cash_receivable': cash_claim,
                'share_receivable_value': sum(shares_values.values()),
            })
        equity.append(equity_row)
        daily_return = nav / previous_nav - 1
        daily_row = {'date': day, 'daily_return': daily_return,
                      'executed_turnover': traded / (2 * previous_nav), 'cash_ratio': spendable_cash / nav,
                      'rebalance_scheduled': bool(scheduled), 'risk_budget_breached': bool(breach),
                      'volatility_target_estimated_annualized': volatility_estimate,
                      'volatility_target_scale': target_exposure_scale,
                      'volatility_target_applied': bool(target_exposure_scale < 1.0),
                      'drawdown_stop_active': bool(drawdown_stop_active),
                      'drawdown_stop_triggered': bool(drawdown_stop_triggered)}
        if contract_version in {4, 5}:
            daily_row.update({
                'cash_receivable': cash_claim,
                'share_receivable_value': sum(shares_values.values()),
            })
        if tax_book is not None:
            equity_row.update({'dividend_tax_payable': tax_payable, 'spendable_cash': spendable_cash})
            daily_row.update({'dividend_tax_payable': tax_payable, 'spendable_cash': spendable_cash})
        daily.append(daily_row)
        completed_returns.append(daily_return)
        previous_nav = nav
        peak_nav = max(peak_nav, nav)
        for instrument in price_panel.loc[day].index:
            close = market_price(day, instrument, 'close')
            if close is not None:
                last_close[instrument] = close
        if action_schedule is not None:
            claim_names = {action_by_id[event_id]['instrument'] for event_id in stock_receivables}
            for event in action_schedule['ex_events'].get(day, []):
                instrument = event['instrument']
                if ((instrument in holdings or instrument in claim_names)
                        and market_price(day, instrument, 'close') is None
                        and bool(fact(day, instrument)['suspended'])):
                    last_close[instrument] = float(fact(day, instrument)['limit_reference_price'])
    artifacts = {'equity_curve': pd.DataFrame(equity), 'daily_metrics': pd.DataFrame(daily),
                 'fills': pd.DataFrame(fills, columns=_FILL_COLUMNS)}
    if contract_version in {4, 5}:
        artifacts['corporate_actions'] = pd.DataFrame(action_ledger, columns=[
            'date', 'event_id', 'instrument', 'event', 'eligible_record_shares',
            'cash_receivable_cny', 'stock_receivable_shares', 'available_cash_delta_cny',
        ])
    if tax_book is not None:
        artifacts['dividend_tax_ledger'] = pd.DataFrame(tax_ledger, columns=[
            'date', 'instrument', 'event', 'tax_cny', 'cash_delta_cny', 'payable_after_cny',
        ])
    returns = artifacts['daily_metrics']['daily_return'].to_numpy(dtype=float)
    volatility = float(returns.std(ddof=1)) * math.sqrt(252) if len(returns) > 1 else 0.
    wealth = np.r_[float(config['initial_capital']), artifacts['equity_curve']['portfolio_value'].to_numpy(dtype=float)]
    fill_frame = artifacts['fills']
    requested_notional = float((fill_frame['target_shares'] * fill_frame['gross_execution_price']).sum())
    filled_notional = float((fill_frame['filled_shares'] * fill_frame['gross_execution_price']).sum())
    try:
        annualized_return = math.expm1(math.log(nav / config['initial_capital']) * 252 / len(dates))
    except (OverflowError, ValueError) as exc:
        raise ContractError('v3 annualized return exceeds finite precision') from exc
    drawdown_trigger_dates = artifacts['daily_metrics'].loc[
        artifacts['daily_metrics']['drawdown_stop_triggered'], 'date'
    ].tolist()
    summary = {
        'cumulative_return': nav / config['initial_capital'] - 1,
        'annualized_return': annualized_return,
        'annualized_volatility': volatility,
        'sharpe_ratio': float(returns.mean() * 252 / volatility) if volatility > 1e-12 else None,
        'max_drawdown': float(np.max(1 - wealth / np.maximum.accumulate(wealth))),
        'avg_daily_turnover': float(artifacts['daily_metrics']['executed_turnover'].mean()),
        'win_rate': float((returns > 0).mean()),
        'total_commission_cny': float(fill_frame['commission_fee'].sum()),
        'total_stamp_duty_cny': float(fill_frame['stamp_duty_fee'].sum()),
        'total_slippage_cny': float(fill_frame['slippage_cost'].sum()),
        'total_impact_cny': float(fill_frame['impact_cost'].sum()),
        'requested_notional_cny': requested_notional, 'filled_notional_cny': filled_notional,
        'fill_ratio': filled_notional / requested_notional if requested_notional else None,
        'risk_budget_breach_sessions': int(artifacts['daily_metrics']['risk_budget_breached'].sum()),
        'drawdown_stop_triggered': bool(drawdown_trigger_dates),
        'drawdown_stop_trigger_date': drawdown_trigger_dates[0] if drawdown_trigger_dates else None,
        'drawdown_stop_sessions': int(artifacts['daily_metrics']['drawdown_stop_active'].sum()),
        'volatility_target_applied_sessions': int(artifacts['daily_metrics']['volatility_target_applied'].sum()),
        'minimum_volatility_target_scale': float(artifacts['daily_metrics']['volatility_target_scale'].min()),
    }
    if contract_version in {4, 5}:
        terminal_share_claims = share_receivable_values(dates[-1], 'close')
        summary.update({
            'corporate_action_event_count': len(action_schedule['dividend_events']),
            'terminal_cash_receivable_cny': total_cash_receivable(),
            'terminal_stock_receivable_shares': int(sum(stock_receivables.values())),
            'terminal_stock_receivable_value_cny': float(sum(terminal_share_claims.values())),
        })
    if tax_book is not None:
        summary.update({'total_dividend_tax_cny': total_tax,
                        'terminal_dividend_tax_payable_cny': tax_payable})
    manifest = {
        'contract_version': contract_version, 'schema_version': '1.0.0',
        'backtest_config_generation_id': config['generation_id'],
        'portfolio_definition_generation_id': portfolio_definition['generation_id'],
        'target_weight_bindings': [], 'price_source_binding': config['price_source_binding'],
        'execution_facts_binding': config['execution_facts_binding'],
        'execution_semantics': (
            'chronological_raw_daily_t1_v5_domestic_individual_tax' if tax_book is not None
            else 'chronological_raw_daily_t1_v4_corporate_actions' if contract_version == 4
            else 'chronological_raw_daily_t1_v3'),
        'period_start': dates[0], 'period_end': dates[-1], 'trading_days': len(dates), 'summary_metrics': summary,
        'run_id': str(uuid.uuid5(uuid.NAMESPACE_URL, sha256_json({'config': config['generation_id'],
                          'portfolio': portfolio_definition['generation_id'], 'summary': summary}))),
        'created_at': '1970-01-01T00:00:00+00:00', 'quality_report_checksum_sha256': '0' * 64,
        'generation_id': '0' * 64, 'manifest_digest_sha256': '0' * 64,
    }
    if contract_version in {4, 5}:
        manifest['corporate_action_binding'] = config['corporate_action_binding']
        manifest['corporate_action_semantics'] = {
            'entitlement_rule': 'record_date_end_of_session_shares',
            'ex_date_receivables': 'included_in_nav_not_available_for_orders',
            'cash_settlement': 'spendable_on_pay_date_session',
            'stock_settlement': 'included_in_nav_on_ex_date_and_sellable_from_session_after_div_listdate',
            'fractional_stock_entitlement': 'reject',
            'rights_issue': 'reviewed_complete_window_exclusion_list_required',
        }
    if tax_book is not None:
        manifest['dividend_tax_review_binding'] = config['dividend_tax_review_binding']
        manifest['dividend_tax_semantics'] = config['dividend_tax_account_model']
        manifest['terminal_dividend_tax_book_state'] = tax_book.snapshot()
    for name, frame in artifacts.items():
        manifest[name + '_artifact'] = {
            'file': name + '.parquet', 'checksum_sha256': '0' * 64, 'row_count': len(frame),
            'columns': list(frame.columns), 'dtypes': {column: str(dtype) for column, dtype in frame.dtypes.items()},
            'serialization_profile_id': 'parquet-v1',
        }
    return manifest, artifacts
