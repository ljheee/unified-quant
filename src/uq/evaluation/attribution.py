"""Recompute security contributions to reviewed backtest NAV changes.

This is accounting attribution, not a causal factor model. It tracks the value
of held shares and unpaid claims through fills and settlement; absent historical
classification or style data remains explicitly unverified.
"""
from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..backtest.execution_facts import ExecutionFactsStore, RawExecutionPriceStore, facts_binding
from ..errors import ContractError
from ..models.factor_exposures import normalize_exposure_panel
from .exposures import calculate_position_exposures
from .report import _verified_result


def _finite(value: object, label: str, *, minimum: float | None = None) -> float:
    if isinstance(value, (bool, np.bool_)):
        raise ContractError(f'invalid attribution {label}')
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ContractError(f'invalid attribution {label}') from exc
    if not math.isfinite(number) or (minimum is not None and number < minimum):
        raise ContractError(f'invalid attribution {label}')
    return number


def _same_money(actual: float, expected: float, label: str) -> None:
    tolerance = max(0.02, 1e-10 * max(abs(actual), abs(expected)))
    if not math.isclose(actual, expected, rel_tol=0, abs_tol=tolerance):
        raise ContractError(f'attribution {label} does not reconcile')


def calculate_nav_attribution(
    *, config: dict, equity: pd.DataFrame, fills: pd.DataFrame,
    raw_prices: pd.DataFrame, execution_facts: pd.DataFrame,
    corporate_actions: pd.DataFrame | None = None,
    tax_ledger: pd.DataFrame | None = None,
    daily_metrics: pd.DataFrame | None = None,
    industry_exposures: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Attribute NAV deltas to securities, costs, receivables and v5 dividend tax.

    The reviewed equity, fills, raw prices and facts are expected as inputs.
    `calculate_position_exposures` independently reconstructs end-of-day share
    and claim values and checks them against equity before attribution starts.
    """
    version = config.get('contract_version')
    if version not in {3, 4, 5}:
        raise ContractError('NAV attribution requires a v3/v4/v5 backtest')
    if version == 5:
        required_tax = {'date', 'instrument', 'event', 'tax_cny',
                        'cash_delta_cny', 'payable_after_cny'}
        if tax_ledger is None or required_tax - set(tax_ledger):
            raise ContractError('v5 attribution requires its dividend-tax ledger')
    elif tax_ledger is not None:
        raise ContractError('older attribution rejects a dividend-tax ledger')
    required_fill = {
        'date', 'instrument', 'side', 'filled_shares', 'status',
        'gross_execution_price', 'net_execution_price', 'commission_fee',
        'stamp_duty_fee', 'slippage_cost', 'impact_cost',
    }
    if required_fill - set(fills):
        raise ContractError('attribution fills lack execution and fee fields')
    exposures = calculate_position_exposures(
        config=config, equity=equity, fills=fills, raw_prices=raw_prices,
        execution_facts=execution_facts, corporate_actions=corporate_actions,
        include_position_snapshots=True,
    )
    snapshots = exposures['position_snapshots']
    days = [row['date'] for row in snapshots]
    day_set = set(days)
    metric_returns: dict[str, float] | None = None
    if daily_metrics is not None:
        if {'date', 'daily_return'} - set(daily_metrics):
            raise ContractError('attribution daily metrics lack returns')
        metric_returns = {}
        for row in daily_metrics[['date', 'daily_return']].itertuples(index=False):
            day = str(row.date)
            if day in metric_returns or day not in day_set:
                raise ContractError('attribution daily metric calendar differs from equity')
            metric_returns[day] = _finite(row.daily_return, 'daily return')
        if set(metric_returns) != day_set:
            raise ContractError('attribution daily metric calendar differs from equity')
    fills_by_day: dict[str, list[dict]] = {day: [] for day in days}
    for row in fills.to_dict('records'):
        day = str(row['date'])
        if day not in day_set:
            raise ContractError('attribution fill lies outside the backtest calendar')
        fills_by_day[day].append(row)

    action_by_day: dict[str, list[dict]] = {day: [] for day in days}
    if corporate_actions is not None:
        for row in corporate_actions.to_dict('records'):
            day = str(row['date'])
            if day not in day_set:
                raise ContractError('attribution company action lies outside the backtest calendar')
            action_by_day[day].append(row)
    tax_by_day: dict[str, list[dict]] = {day: [] for day in days}
    if tax_ledger is not None:
        for row in tax_ledger.to_dict('records'):
            day = str(row['date'])
            if day not in day_set:
                raise ContractError('attribution tax ledger lies outside the backtest calendar')
            tax_by_day[day].append(row)

    # The owning facts reader validates the whole published table. Attribution
    # needs classifications only for names that can contribute PnL; retaining
    # every market-wide fact key here can multiply memory use on annual runs.
    relevant = set(fills['instrument'])
    for snapshot in snapshots:
        relevant.update(snapshot['economic_position_values_cny'])
        relevant.update(snapshot['cash_claim_values_cny'])
    if corporate_actions is not None:
        relevant.update(corporate_actions['instrument'])
    relevant_facts = execution_facts.loc[
        execution_facts['instrument'].isin(relevant), ['date', 'instrument', 'industry']
    ]
    industry: dict[tuple[str, str], str | None] = {}
    for row in relevant_facts.itertuples(index=False):
        key = str(row.date), str(row.instrument)
        if key in industry:
            raise ContractError('duplicate attribution industry key')
        if row.industry is not None and not (isinstance(row.industry, str) and row.industry.strip()):
            raise ContractError('invalid attribution industry classification')
        industry[key] = row.industry
    if industry_exposures is not None:
        normalized = normalize_exposure_panel(industry_exposures, ["industry"])
        for row in normalized.loc[
            normalized["instrument"].isin(relevant), ["datetime", "instrument", "industry"]
        ].itertuples(index=False):
            key = str(row.datetime), str(row.instrument)
            if key[0] not in day_set:
                raise ContractError("industry exposure lies outside the attribution calendar")
            industry[key] = str(row.industry)

    by_security: dict[str, float] = defaultdict(float)
    by_industry: dict[str, float] = defaultdict(float)
    unclassified = 0.0
    total_cost = defaultdict(float)
    daily: list[dict[str, Any]] = []
    previous_economic: dict[str, float] = {}
    previous_cash_claim: dict[str, float] = {}
    previous_nav = _finite(config['initial_capital'], 'initial capital', minimum=1e-12)
    previous_cash = previous_nav
    previous_tax_payable = 0.
    total_dividend_tax = 0.

    for snapshot, equity_row in zip(snapshots, equity.to_dict('records')):
        day = snapshot['date']
        economic = snapshot['economic_position_values_cny']
        cash_claim = snapshot['cash_claim_values_cny']
        current_nav = _finite(equity_row['portfolio_value'], 'portfolio value', minimum=0.0)
        current_cash = _finite(equity_row['cash'], 'cash', minimum=0.0)
        current_tax_payable = (_finite(equity_row['dividend_tax_payable'],
                                       'dividend tax payable', minimum=0.0)
                               if version == 5 else 0.)
        tax_expense: dict[str, float] = defaultdict(float)
        tax_cash_delta = 0.
        running_payable = previous_tax_payable
        for index, entry in enumerate(tax_by_day[day]):
            event = entry['event']
            amount = _finite(entry['tax_cny'], 'dividend tax', minimum=0.0)
            delta = _finite(entry['cash_delta_cny'], 'dividend tax cash delta')
            name = entry['instrument']
            if event == 'prior_session_tax_debit':
                if (index != 0 or name != '' or amount != 0.
                        or previous_tax_payable <= 0.
                        or abs(delta + previous_tax_payable) > 1e-8):
                    raise ContractError('attribution prior-session tax debit is invalid')
            elif event == 'sale_day_tax_accrual':
                sold = any(fill['instrument'] == name and fill['side'] == 'sell'
                           and fill['status'] == 'filled' and fill['filled_shares'] > 0
                           for fill in fills_by_day[day])
                if not isinstance(name, str) or not name or not sold or amount <= 0. or delta != 0.:
                    raise ContractError('attribution sale-day tax accrual lacks a filled sale')
                tax_expense[name] += amount
                total_dividend_tax += amount
            else:
                raise ContractError('attribution tax ledger has an unknown event')
            tax_cash_delta += delta
            running_payable += amount + delta
            if (running_payable < -1e-8
                    or abs(_finite(entry['payable_after_cny'], 'tax payable after', minimum=0.0)
                           - running_payable) > 1e-8):
                raise ContractError('attribution tax ledger payable does not reconcile')
        if abs(current_tax_payable - running_payable) > 1e-8:
            raise ContractError('attribution dividend-tax payable does not reconcile')
        trade_cash: dict[str, float] = defaultdict(float)
        drag: dict[str, float] = defaultdict(float)
        day_cost = defaultdict(float)
        for fill in fills_by_day[day]:
            quantity = fill['filled_shares']
            if (isinstance(quantity, (bool, np.bool_))
                    or not isinstance(quantity, (int, np.integer)) or quantity < 0):
                raise ContractError('invalid attribution filled shares')
            if not quantity:
                for label in ('commission_fee', 'stamp_duty_fee', 'slippage_cost', 'impact_cost'):
                    if _finite(fill[label], label, minimum=0.0):
                        raise ContractError('unfilled attribution order carries execution costs')
                continue
            name = fill['instrument']
            side = fill['side']
            if not isinstance(name, str) or not name or side not in {'buy', 'sell'}:
                raise ContractError('invalid attribution fill key or side')
            gross = _finite(fill['gross_execution_price'], 'gross price', minimum=0.0)
            net = _finite(fill['net_execution_price'], 'net price', minimum=0.0)
            commission = _finite(fill['commission_fee'], 'commission', minimum=0.0)
            stamp = _finite(fill['stamp_duty_fee'], 'stamp duty', minimum=0.0)
            slippage = _finite(fill['slippage_cost'], 'slippage', minimum=0.0)
            impact = _finite(fill['impact_cost'], 'impact', minimum=0.0)
            if gross <= 0 or net <= 0 or (side == 'buy' and stamp):
                raise ContractError('invalid attribution execution price or stamp duty')
            price_drag = quantity * (gross - net if side == 'buy' else net - gross)
            _same_money(-price_drag, slippage + impact, 'slippage and impact')
            cash_delta = quantity * net * (-1 if side == 'buy' else 1) - commission - stamp
            trade_cash[name] += cash_delta
            drag[name] += price_drag - commission - stamp
            for label, value in (('commission_cny', commission), ('stamp_duty_cny', stamp),
                                 ('slippage_cny', slippage), ('impact_cny', impact)):
                day_cost[label] += value

        settlement: dict[str, float] = defaultdict(float)
        for action in action_by_day[day]:
            if action['event'] != 'cash_paid':
                continue
            name = action['instrument']
            amount = _finite(action['available_cash_delta_cny'], 'cash settlement', minimum=0.0)
            if not isinstance(name, str) or not name:
                raise ContractError('invalid attribution settlement instrument')
            settlement[name] += amount
        _same_money(current_cash - previous_cash,
                    sum(trade_cash.values()) + sum(settlement.values()) + tax_cash_delta,
                    'cash movement')

        names = set(previous_economic) | set(economic) | set(previous_cash_claim) | set(cash_claim)
        names |= set(trade_cash) | set(settlement) | set(tax_expense)
        security_pnl: dict[str, float] = {}
        gross_pnl = 0.0
        industry_pnl: dict[str, float] = defaultdict(float)
        day_unclassified = 0.0
        for name in sorted(names):
            pnl = (economic.get(name, 0.0) + cash_claim.get(name, 0.0)
                   - previous_economic.get(name, 0.0) - previous_cash_claim.get(name, 0.0)
                   + trade_cash.get(name, 0.0) + settlement.get(name, 0.0)
                   - tax_expense.get(name, 0.0))
            security_pnl[name] = pnl
            by_security[name] += pnl
            gross_pnl += pnl - drag.get(name, 0.0) + tax_expense.get(name, 0.0)
            category = industry.get((day, name))
            if category is None:
                day_unclassified += pnl
            else:
                industry_pnl[category] += pnl
                by_industry[category] += pnl
        unclassified += day_unclassified
        nav_change = current_nav - previous_nav
        if metric_returns is not None:
            if abs(nav_change / previous_nav - metric_returns[day]) > 1e-10:
                raise ContractError('attribution daily return does not reconcile')
        _same_money(sum(security_pnl.values()), nav_change, 'NAV change')
        _same_money(gross_pnl + sum(drag.values()) - sum(tax_expense.values()),
                    nav_change, 'gross and cost split')
        _same_money(sum(industry_pnl.values()) + day_unclassified, nav_change, 'industry split')
        for label, value in day_cost.items():
            total_cost[label] += value
        daily.append({
            'date': day, 'opening_nav_cny': previous_nav, 'closing_nav_cny': current_nav,
            'nav_change_cny': nav_change,
            'gross_price_and_entitlement_pnl_cny': gross_pnl,
            'execution_and_fee_drag_cny': sum(drag.values()),
            'costs_cny': dict(day_cost),
            'cash_settled_cny': sum(settlement.values()),
            'cash_claim_ending_cny': sum(cash_claim.values()),
            'stock_claim_ending_cny': sum(snapshot['stock_claim_values_cny'].values()),
            'security_pnl_cny': security_pnl,
            'industry_pnl_cny': dict(sorted(industry_pnl.items())),
            'unclassified_industry_pnl_cny': day_unclassified,
            **({'dividend_tax_accrued_cny': sum(tax_expense.values()),
                'dividend_tax_cash_debited_cny': -tax_cash_delta,
                'dividend_tax_payable_ending_cny': current_tax_payable}
               if version == 5 else {}),
        })
        previous_economic, previous_cash_claim = economic, cash_claim
        previous_nav, previous_cash = current_nav, current_cash
        previous_tax_payable = current_tax_payable

    _same_money(sum(by_security.values()), previous_nav - float(config['initial_capital']),
                'period NAV change')
    return {
        'profile': 'backtest_nav_attribution_v2' if version == 5 else 'backtest_nav_attribution_v1',
        'scope': 'diagnostic_only_no_quality_authorization',
        'daily': daily,
        'summary': {
            'initial_nav_cny': float(config['initial_capital']),
            'final_nav_cny': previous_nav,
            'nav_change_cny': previous_nav - float(config['initial_capital']),
            'by_security_pnl_cny': dict(sorted(by_security.items())),
            'by_industry_pnl_cny': dict(sorted(by_industry.items())),
            'unclassified_industry_pnl_cny': unclassified,
            'costs_cny': dict(total_cost),
            **({'dividend_tax_cny': total_dividend_tax,
                'terminal_dividend_tax_payable_cny': previous_tax_payable}
               if version == 5 else {}),
            'industry_source_status': (
                'reviewed_exposure_panel_not_historical_pit_verified'
                if industry_exposures is not None
                else 'source_declared_not_historical_pit_verified'
            ),
            'market_cap_and_style_attribution_status': 'unavailable_without_governed_exposures',
        },
    }


def evaluate_published_attribution(
    *, backtest_root: Path, backtest_generation: str,
    factor_exposure_generation_id: str | None = None,
    factor_exposure_root: Path | None = None,
) -> dict[str, Any]:
    """Read reviewed v3/v4/v5 artifacts and recompute the accounting attribution."""
    root = Path(backtest_root)
    backtest, config, artifacts = _verified_result(root, backtest_generation)
    if backtest['contract_version'] not in {3, 4, 5}:
        raise ContractError('NAV attribution requires a v3/v4/v5 backtest')
    raw_binding, raw = RawExecutionPriceStore(root).read_window(
        config['start_date'], config['end_date'], config['price_source_binding'],
    )
    facts_manifest, facts = ExecutionFactsStore(root).read(
        config['execution_facts_binding']['generation_id']
    )
    if facts_binding(facts_manifest) != config['execution_facts_binding']:
        raise ContractError('attribution execution facts differ from reviewed config')
    industry_exposures = None
    exposure_binding = None
    if factor_exposure_generation_id is not None:
        from ..research_chain.owning_contracts import FactorExposureStore

        exposure_root = Path(factor_exposure_root or root).resolve()
        exposures = FactorExposureStore(exposure_root)
        exposure_manifest, industry_exposures = exposures.read_frame(
            factor_exposure_generation_id
        )
        if exposure_manifest["controls"] != ["industry"]:
            raise ContractError("NAV attribution exposure panel must declare only industry")
        if (
            exposure_manifest["coverage_start_date"] > config["start_date"]
            or exposure_manifest["coverage_end_date"] < config["end_date"]
        ):
            raise ContractError("NAV attribution exposure panel does not cover the backtest")
        exposure_binding = {
            "generation_id": factor_exposure_generation_id,
            "manifest_digest_sha256": exposure_manifest["manifest_digest_sha256"],
            "data_checksum_sha256": exposure_manifest["data_checksum_sha256"],
            "source_id": exposure_manifest["source_id"],
            "source_approval_ref": exposure_manifest["source_approval_ref"],
            "store_root": str(exposure_root),
        }
    report = calculate_nav_attribution(
        config=config, equity=artifacts['equity_curve'], fills=artifacts['fills'],
        raw_prices=raw, execution_facts=facts,
        corporate_actions=artifacts.get('corporate_actions') if backtest['contract_version'] in {4, 5} else None,
        tax_ledger=artifacts.get('dividend_tax_ledger') if backtest['contract_version'] == 5 else None,
        daily_metrics=artifacts['daily_metrics'],
        industry_exposures=industry_exposures,
    )
    summary = report['summary']['costs_cny']
    for report_field, result_field in (
        ('commission_cny', 'total_commission_cny'),
        ('stamp_duty_cny', 'total_stamp_duty_cny'),
        ('slippage_cny', 'total_slippage_cny'),
        ('impact_cny', 'total_impact_cny'),
    ):
        _same_money(summary.get(report_field, 0.0),
                    _finite(backtest['summary_metrics'][result_field], result_field),
                    f'published {result_field}')
    if backtest['contract_version'] == 5:
        for field in ('total_dividend_tax_cny', 'terminal_dividend_tax_payable_cny'):
            report_field = ('dividend_tax_cny' if field == 'total_dividend_tax_cny' else field)
            _same_money(report['summary'][report_field],
                        _finite(backtest['summary_metrics'][field], field), f'published {field}')
    report['source_bindings'] = {
        'backtest': {'generation_id': backtest_generation,
                     'manifest_digest_sha256': backtest['manifest_digest_sha256']},
        'config': {'generation_id': config['generation_id'],
                   'manifest_digest_sha256': config['manifest_digest_sha256']},
        'raw_prices': raw_binding,
        'execution_facts': config['execution_facts_binding'],
    }
    if backtest['contract_version'] in {4, 5}:
        report['source_bindings']['corporate_action'] = config['corporate_action_binding']
    if backtest['contract_version'] == 5:
        report['source_bindings']['dividend_tax_review'] = config['dividend_tax_review_binding']
    if exposure_binding is not None:
        report['source_bindings']['factor_exposure_panel'] = exposure_binding
    return report
