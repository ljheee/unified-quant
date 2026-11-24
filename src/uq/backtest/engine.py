"""Backtest layer: simulate execution of target weights with costs and guards."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
import pyarrow as arrow
import pyarrow.parquet as parquet

from ..contracts.canonical_v2 import file_sha256_bytes, fsync_dir, fsync_tree
from ..contracts.model_layer import (
    ModelContractLoader,
    bind_reviewed_quality_decision,
    model_manifest_identities,
    resolve_subject_quality_decision,
    reviewed_allowed_statuses,
)
from ..errors import ContractError
from ..risk.contracts import ORDER_GATE_EXECUTABLE_ACTIONS

ANNUALIZATION_DAYS = 252
_FILL_COLUMNS = [
    "date", "instrument", "side", "target_shares", "filled_shares",
    "gross_execution_price", "net_execution_price", "commission_fee",
    "stamp_duty_fee", "status",
]
# cr.md latent B5 / spec 7.3: this engine can execute allow/warn/resize (resize via
# an allowed_shares constraint) and nothing else.  Listing the executable set rather
# than the blocked set means de_risk, flatten, escalate_review or an action added to
# the schema later blocks the order instead of executing it unexamined.  The fill
# status stays "skipped_risk_blocked" for every one of them.


def _order_direction(target_shares: int, current_total: int) -> str:
    return "sell" if target_shares < current_total else "buy"


def _candidate_shares(target_shares: int, current_total: int) -> int:
    return abs(target_shares - current_total)


class BacktestEngine:
    """Daily T+1-open backtest engine."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def run(
        self,
        *,
        config: dict[str, Any],
        portfolio_definition: dict[str, Any],
        weight_partitions: dict[str, pd.DataFrame],
        price_panel: pd.DataFrame,
        suspension_dates: set[tuple[str, str]] | None = None,
        corporate_action_instruments: set[str] | None = None,
        quality_decision: dict[str, Any] | None = None,
        risk_gate: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        execution_facts: pd.DataFrame | None = None,
        corporate_action_events: pd.DataFrame | None = None,
        tax_review_path: Path | str | None = None,
        terminal_liquidation: bool = False,
        scheduled_decision_dates: set[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
        """Run a deterministic daily backtest.

        Args:
            config: validated backtest_config.v1 manifest.
            portfolio_definition: for constraint metadata.
            weight_partitions: {decision_date: DataFrame[instrument, weight]}.
            price_panel: DataFrame with MultiIndex (date, instrument), columns
                [open, close, volume].
            suspension_dates: {(date, instrument)} pairs marked suspended.
            corporate_action_instruments: instruments with corp actions in period.
            quality_decision: external reviewed quality decision.

        Returns:
            (manifest, artifacts) where artifacts has keys equity_curve,
            daily_metrics, fills.
        """
        if config.get("contract_version") in {3, 4, 5}:
            from .engine_v3 import run_v3
            arguments = dict(
                config=config, portfolio_definition=portfolio_definition,
                weight_partitions=weight_partitions, price_panel=price_panel,
                execution_facts=execution_facts, suspension_dates=suspension_dates,
                risk_gate=risk_gate,
                terminal_liquidation=terminal_liquidation,
                scheduled_decision_dates=scheduled_decision_dates,
            )
            if config.get("contract_version") in {4, 5}:
                from .engine_v3 import run_v4, run_v5
                from ..research_chain.owning_contracts import BacktestMarketDatasetStore
                if corporate_action_events is None:
                    raise ContractError("v4/v5 backtest requires its reviewed corporate-action event panel")
                if corporate_action_instruments:
                    raise ContractError("v4 excludes rights issues through its reviewed event panel")
                binding = config["corporate_action_binding"]
                BacktestMarketDatasetStore(self.root).read_frame(
                    binding["dataset_generation_id"], binding["data_checksum_sha256"],
                    dataset_type="corporate_action_events",
                )
                if config["contract_version"] == 5:
                    if tax_review_path is None:
                        raise ContractError("v5 requires a domestic-individual tax review document")
                    return run_v5(**arguments, corporate_action_events=corporate_action_events,
                                  tax_review_path=tax_review_path, market_root=self.root)
                if tax_review_path is not None:
                    raise ContractError("tax review requires a v5 backtest config")
                return run_v4(**arguments, corporate_action_events=corporate_action_events)
            if tax_review_path is not None:
                raise ContractError("tax review requires a v5 backtest config")
            if corporate_action_events is not None:
                raise ContractError("corporate-action event accounting requires a v4 backtest config")
            return run_v3(**arguments, corporate_action_instruments=corporate_action_instruments)
        if scheduled_decision_dates is not None:
            raise ContractError("explicit scheduled decisions require a v3/v4 backtest config")
        if terminal_liquidation:
            raise ContractError("terminal liquidation requires a v3/v4 backtest config")
        if config.get("contract_version", 1) not in {1, 2}:
            raise ContractError("unsupported backtest config version")
        if execution_facts is not None:
            raise ContractError("execution facts require a v3/v4 backtest config")
        if corporate_action_events is not None:
            raise ContractError("corporate-action event accounting requires a v4 backtest config")
        if tax_review_path is not None:
            raise ContractError("tax review requires a v5 backtest config")
        cost_model = config["cost_model"]
        commission_rate = cost_model["commission_bps"] / 10000.0
        stamp_duty_rate = cost_model["stamp_duty_bps"] / 10000.0
        slippage_rate = cost_model["slippage_bps"] / 10000.0
        board_lot = config["execution_model"].get("board_lot", 100)
        participation_cap = config["execution_model"].get("volume_participation_cap", 0.10)
        limit_ratio = config["limit_rules"]["limit_ratio"]

        initial_capital = config["initial_capital"]
        start_date = config["start_date"]
        end_date = config["end_date"]

        # Fail-closed: reject any weight partition containing a corporate-action instrument
        ca_instruments = corporate_action_instruments or set()
        if ca_instruments:
            for date_key, weights_df in weight_partitions.items():
                instruments_in_weights = set(weights_df["instrument"].tolist())
                overlap = instruments_in_weights & ca_instruments
                if overlap:
                    raise ContractError(
                        f"corporate-action instruments {sorted(overlap)} found in weight partitions on {date_key}; "
                        "they must be excluded at universe filtering time"
                    )

        # Sort decision dates
        sorted_dates = sorted(weight_partitions.keys())
        if not sorted_dates:
            raise ContractError("no weight partitions provided")

        trading_dates = sorted(set(price_panel.index.get_level_values("date")))
        trading_dates = [d for d in trading_dates if start_date <= d <= end_date]
        if not trading_dates:
            raise ContractError(f"no trading dates between {start_date} and {end_date}")

        cash = initial_capital
        holdings: dict[str, int] = {}  # instrument -> total shares held
        prev_close_prices: dict[str, float] = {}
        # cr.md 8.64: the last close each instrument actually printed, kept apart
        # from `prev_close_prices`.  The two answer different questions -- the
        # former is "what is this holding worth today", the latter is "what does
        # the next session's limit test compare against" (cr.md FC-M7) -- and a
        # per-session panel legitimately omits a suspended name, so the valuation
        # has to be able to say "unchanged since it last traded".
        last_close_prices: dict[str, float] = {}
        fills_rows: list[dict[str, Any]] = []
        equity_rows: list[dict[str, Any]] = []
        metrics_rows: list[dict[str, Any]] = []


        for i, date in enumerate(trading_dates):
            day_data = price_panel.loc[date]

            # cr.md 8.64: record what the panel actually carries this session, so
            # the valuation below can tell "suspended today" (carried before, absent
            # now) from "never existed" (a weight against a price that is not in
            # the panel at all).  This runs *before* the valuation, so the fallback
            # only ever sees prices from strictly earlier sessions.
            for inst in day_data.index:
                cp = day_data.loc[inst, "close"]
                if not pd.isna(cp) and cp > 0:
                    last_close_prices[inst] = float(cp)

            # --- Mark to market at close ---
            total_holdings_value = 0.0
            for inst, shares in holdings.items():
                if inst in day_data.index:
                    close_price = day_data.loc[inst, "close"]
                    if pd.isna(close_price) or close_price <= 0:
                        raise ContractError(f"missing or invalid close price for {inst} on {date}")
                    total_holdings_value += shares * float(close_price)
                else:
                    # cr.md 8.64: a name the panel carries on *some* session but not
                    # on this one is suspended, not missing -- the execution branch
                    # below records `skipped_suspended` for exactly this shape and
                    # keeps holding it.  Refusing the whole run here contradicted
                    # that: one multi-session suspension (300948.XSHE over
                    # 2025-09-22..09-26) killed the full-A backtest at the last
                    # stage.  Value the position at its last traded close so the
                    # equity curve stays continuous, which is what "the session had
                    # no trade" means for a portfolio.
                    #
                    # A name the panel *never* carries is a different failure: the
                    # weights were built against a price that does not exist, so it
                    # still fails closed.
                    last_close = last_close_prices.get(inst)
                    if last_close is None:
                        raise ContractError(f"price data missing for held instrument {inst} on {date}")
                    total_holdings_value += shares * last_close
            nav = cash + total_holdings_value

            equity_rows.append({
                "date": date,
                "portfolio_value": nav,
                "cash": cash,
                "holdings_value": total_holdings_value,
            })

            daily_return = ((nav / equity_rows[-2]["portfolio_value"]) - 1.0) if i > 0 and equity_rows[-2]["portfolio_value"] > 0 else 0.0

            day_fills = [f for f in fills_rows if f["date"] == date and f["status"] == "filled"]
            day_turnover_value = sum(abs(f["filled_shares"] * f["net_execution_price"]) for f in day_fills)
            executed_turnover = (day_turnover_value / nav / 2.0) if nav > 0 else 0.0

            metrics_rows.append({
                "date": date,
                "daily_return": daily_return,
                "executed_turnover": round(executed_turnover, 10),
                "cash_ratio": round(cash / nav, 8) if nav > 0 else 1.0,
            })

            # --- Rebalance: check if this decision date has targets ---
            if date not in weight_partitions:
                # Keep the reference price current on every session, not only on
                # rebalance dates. With a non-daily decision model the gap between
                # two execution days spans many sessions, and updating only on
                # execution days would make the limit test on the next execution day
                # compare against a close that is several sessions stale (cr.md FC-M7).
                for inst in day_data.index:
                    cp = day_data.loc[inst, "close"]
                    if not pd.isna(cp) and cp > 0:
                        prev_close_prices[inst] = float(cp)
                continue

            weights_df = weight_partitions[date]
            target_weights = dict(zip(weights_df["instrument"], weights_df["weight"])) if len(weights_df) > 0 else {}
            
            # The decision date's close is the reference price for the limit checks on
            # the following execution day. Seeding it here matters when the *first*
            # rebalance falls on the first session of the panel: the loop above never
            # ran, so `prev_close_prices` is still empty and the limit test below
            # would fall back to the execution day's own open -- a limit that can
            # never trigger, since open*0.9 <= open <= open*1.1 always holds
            # (cr.md FC-M7).
            for inst in day_data.index:
                cp = day_data.loc[inst, "close"]
                if not pd.isna(cp) and cp > 0:
                    prev_close_prices[inst] = float(cp)

            exec_date_idx = i + 1
            if exec_date_idx >= len(trading_dates):
                break
            exec_date = trading_dates[exec_date_idx]
            exec_day_data = price_panel.loc[exec_date]

            # --- Compute target share counts using T-close NAV (spec formula) ---
            target_shares_map: dict[str, int] = {}
            for inst, target_w in sorted(target_weights.items()):
                open_price = exec_day_data.loc[inst, "open"] if inst in exec_day_data.index else None
                if open_price is None or pd.isna(open_price) or open_price <= 0:
                    continue
                raw_target = target_w * nav / (float(open_price) * (1 + slippage_rate))
                floored = int(raw_target / board_lot) * board_lot
                target_shares_map[inst] = max(floored, 0)

            # --- Execute sells first (only prior-day sellable shares) ---
            # "sells first" is a settlement rule, not a comment: one alphabetical
            # pass lets an alphabetically early buy consume cash that a later sell
            # would have freed, so that buy is recorded ``skipped_insufficient_cash``
            # in a run that is really fundable (external review B4).  The side is
            # classified from the *day-start* position, which no later fill can
            # change for another instrument, so sells settle before buys while each
            # group stays in instrument order and the run stays deterministic.
            instruments = sorted(set(holdings) | set(target_shares_map))

            def _side_at_open(instrument: str) -> str:
                target = target_shares_map.get(instrument, 0)
                current = holdings.get(instrument, 0)
                if target < current:
                    return "sell"
                return "buy" if target > current else "hold"

            sides = {instrument: _side_at_open(instrument) for instrument in instruments}
            ordered_instruments = [
                instrument
                for side in ("sell", "buy", "hold")
                for instrument in instruments
                if sides[instrument] == side
            ]
            for inst in ordered_instruments:
                current_total = holdings.get(inst, 0)
                # Sells are settled before buys within one execution day, so a
                # same-session purchase can never be sold again by this loop. That
                # ordering *is* the T+1 rule here; the former `t1_locked` counter was
                # written and cleared inside the same execution block, so it was
                # always empty at this point (cr.md FC-M7).
                current_sellable = current_total
                target_shares = target_shares_map.get(inst, 0)
                
                open_price = exec_day_data.loc[inst, "open"] if inst in exec_day_data.index else None
                volume = exec_day_data.loc[inst, "volume"] if inst in exec_day_data.index else 0.0
                pit_volume = day_data.loc[inst, "volume"] if inst in day_data.index else 0.0
                
                is_suspended = (
                    open_price is None or pd.isna(open_price) or open_price <= 0
                    or volume <= 0
                    or (exec_date, inst) in (suspension_dates or set())
                )
                
                risk_side = _order_direction(target_shares, current_total)
                risk_candidate_shares = _candidate_shares(target_shares, current_total)
                risk_allowed_shares: int | None = None
                # cr.md latent B5: a suspended queue has no execution price (a missing
                # or non-positive open price is exactly what makes it suspended here),
                # so it must not reach a pre-trade gate that requires a positive one.
                # No fill is possible either way, and the suspension branch below
                # records the skipped delta.
                if risk_gate is not None and risk_candidate_shares > 0 and not is_suspended:
                    candidate = {
                        "order_id": f"{date}:{exec_date}:{inst}:{risk_side}",
                        "instrument": inst,
                        "side": risk_side,
                        "shares": risk_candidate_shares,
                    }
                    context = {
                        "execution_date": exec_date,
                        "execution_price": float(open_price) if open_price is not None and not pd.isna(open_price) else 0.0,
                        "previous_close": prev_close_prices.get(inst, float(open_price or 0.0)),
                        "decision_date_volume": float(pit_volume),
                        "holdings": dict(holdings),
                        "cash": cash,
                        "suspended": is_suspended,
                        "sellable_shares": current_sellable,
                        "limit_ratio": limit_ratio,
                        "board_lot": board_lot,
                        "slippage_bps": cost_model["slippage_bps"],
                    }
                    decision = risk_gate(candidate, context)
                    if decision["action"] not in ORDER_GATE_EXECUTABLE_ACTIONS:
                        fills_rows.append(self._fill_row(
                            date=exec_date, instrument=inst, side=risk_side,
                            target_shares=risk_candidate_shares, filled_shares=0,
                            gross_execution_price=context["execution_price"],
                            net_execution_price=context["execution_price"],
                            commission_fee=0, stamp_duty_fee=0,
                            status="skipped_risk_blocked",
                        ))
                        continue
                    if decision["action"] == "resize":
                        allowed = next((
                            constraint["value"]
                            for constraint in decision["constraints"]
                            if constraint.get("instrument") == inst and constraint.get("constraint_type") == "allowed_shares"
                        ), None)
                        if allowed is None:
                            raise ContractError("risk resize decision lacks allowed_shares")
                        allowed_values = [
                            int(constraint["value"])
                            for constraint in decision["constraints"]
                            if constraint.get("instrument") == inst and constraint.get("constraint_type") == "allowed_shares"
                        ]
                        risk_allowed_shares = min(allowed_values)
                
                if is_suspended:
                    # The side is the *intent* at the open, not a placeholder: a name
                    # that is suspended while we wanted to buy must not be recorded as
                    # a sell, or the fill log reports the opposite trade from the one
                    # the weights asked for (cr.md FC-M7).
                    fills_rows.append(self._fill_row(
                        date=exec_date, instrument=inst, side=_side_at_open(inst),
                        target_shares=0, filled_shares=0,
                        gross_execution_price=float(open_price) if open_price is not None and not pd.isna(open_price) else 0.0,
                        net_execution_price=float(open_price) if open_price is not None and not pd.isna(open_price) else 0.0,
                        commission_fee=0, stamp_duty_fee=0, status="skipped_suspended",
                    ))
                    if current_sellable > 0:
                        fills_rows.append(self._fill_row(
                            date=exec_date, instrument=inst, side="sell",
                            target_shares=current_sellable, filled_shares=0,
                            gross_execution_price=float("nan"), net_execution_price=float("nan"),
                            commission_fee=0, stamp_duty_fee=0, status="skipped_suspended",
                        ))
                    continue
                
                prev_close = prev_close_prices.get(inst, float(open_price))
                limit_down_price = prev_close * (1 - limit_ratio)
                limit_up_price = prev_close * (1 + limit_ratio)
                
                if target_shares < current_total:
                    # SELL: reduce to target or liquidate
                    requested_sell_shares = current_total - target_shares
                    shares_to_sell = min(current_sellable, requested_sell_shares)
                    if risk_allowed_shares is not None:
                        shares_to_sell = min(shares_to_sell, risk_allowed_shares)
                    if shares_to_sell <= 0:
                        if current_total - target_shares > 0:
                            fills_rows.append(self._fill_row(
                                date=exec_date, instrument=inst, side="sell",
                                target_shares=current_total - target_shares, filled_shares=0,
                                gross_execution_price=float(open_price), net_execution_price=float(open_price),
                                commission_fee=0, stamp_duty_fee=0, status="skipped_t1_not_sellable",
                            ))
                        continue
                    
                    if float(open_price) <= limit_down_price:
                        fills_rows.append(self._fill_row(
                            date=exec_date, instrument=inst, side="sell",
                            target_shares=shares_to_sell, filled_shares=0,
                            gross_execution_price=float(open_price), net_execution_price=float(open_price),
                            commission_fee=0, stamp_duty_fee=0, status="skipped_limit_down",
                        ))
                        continue
                    
                    volume_cap = int(pit_volume * participation_cap / board_lot) * board_lot
                    if shares_to_sell > volume_cap:
                        fills_rows.append(self._fill_row(
                            date=exec_date, instrument=inst, side="sell",
                            target_shares=shares_to_sell, filled_shares=0,
                            gross_execution_price=float(open_price), net_execution_price=float(open_price),
                            commission_fee=0, stamp_duty_fee=0, status="skipped_volume",
                        ))
                        continue
                    
                    net_price = float(open_price) * (1 - slippage_rate)
                    gross_value = shares_to_sell * float(open_price)
                    commission = gross_value * commission_rate
                    stamp_duty = gross_value * stamp_duty_rate
                    proceeds = gross_value - commission - stamp_duty
                    cash += proceeds
                    holdings[inst] = current_total - shares_to_sell
                    if holdings[inst] <= 0:
                        del holdings[inst]
                    fills_rows.append(self._fill_row(
                        date=exec_date, instrument=inst, side="sell",
                        target_shares=shares_to_sell, filled_shares=shares_to_sell,
                        gross_execution_price=float(open_price), net_execution_price=net_price,
                        commission_fee=commission, stamp_duty_fee=stamp_duty, status="filled",
                    ))
                    
                elif target_shares > current_total:
                    # BUY: increase position or open new
                    shares_to_buy = target_shares - current_total
                    if risk_allowed_shares is not None:
                        shares_to_buy = min(shares_to_buy, risk_allowed_shares)
                    
                    if float(open_price) >= limit_up_price:
                        fills_rows.append(self._fill_row(
                            date=exec_date, instrument=inst, side="buy",
                            target_shares=shares_to_buy, filled_shares=0,
                            gross_execution_price=float(open_price), net_execution_price=float(open_price),
                            commission_fee=0, stamp_duty_fee=0, status="skipped_limit_up",
                        ))
                        continue
                    
                    volume_cap = int(pit_volume * participation_cap / board_lot) * board_lot
                    actual_shares = min(shares_to_buy, max(volume_cap, 0))
                    if actual_shares <= 0:
                        fills_rows.append(self._fill_row(
                            date=exec_date, instrument=inst, side="buy",
                            target_shares=shares_to_buy, filled_shares=0,
                            gross_execution_price=float(open_price), net_execution_price=float(open_price),
                            commission_fee=0, stamp_duty_fee=0, status="skipped_volume",
                        ))
                        continue
                    
                    net_price = float(open_price) * (1 + slippage_rate)
                    cost = actual_shares * net_price
                    commission = cost * commission_rate
                    total_cost = cost + commission
                    if total_cost > cash:
                        fills_rows.append(self._fill_row(
                            date=exec_date, instrument=inst, side="buy",
                            target_shares=actual_shares, filled_shares=0,
                            gross_execution_price=float(open_price), net_execution_price=net_price,
                            commission_fee=0, stamp_duty_fee=0, status="skipped_insufficient_cash",
                        ))
                        continue
                    
                    cash -= total_cost
                    holdings[inst] = current_total + actual_shares
                    fills_rows.append(self._fill_row(
                        date=exec_date, instrument=inst, side="buy",
                        target_shares=actual_shares, filled_shares=actual_shares,
                        gross_execution_price=float(open_price), net_execution_price=net_price,
                        commission_fee=commission, stamp_duty_fee=0, status="filled",
                    ))
            
            # Update prev_close from execution day
            for inst in exec_day_data.index:
                cp = exec_day_data.loc[inst, "close"]
                if not pd.isna(cp) and cp > 0:
                    prev_close_prices[inst] = float(cp)

# Compute summary metrics
        equity_df = pd.DataFrame(equity_rows)
        metrics_df = pd.DataFrame(metrics_rows)
        fills_df = pd.DataFrame(fills_rows) if fills_rows else pd.DataFrame(columns=_FILL_COLUMNS)

        returns = metrics_df["daily_return"].values
        n_days = len(returns)
        final_value = equity_df["portfolio_value"].iloc[-1] if len(equity_df) > 0 else initial_capital

        cumulative_return = final_value / initial_capital - 1.0
        annualized_return = (
            (final_value / initial_capital) ** (ANNUALIZATION_DAYS / max(n_days, 1)) - 1.0
        ) if n_days > 0 else 0.0
        annualized_volatility = float(np.std(returns, ddof=1)) * np.sqrt(ANNUALIZATION_DAYS) if n_days > 1 else 0.0

        if annualized_volatility > 1e-12 and n_days > 1:
            sharpe_ratio = float(np.mean(returns) / np.std(returns, ddof=1)) * np.sqrt(ANNUALIZATION_DAYS)
        else:
            sharpe_ratio = None

        running_max = equity_df["portfolio_value"].cummax()
        drawdowns = 1.0 - equity_df["portfolio_value"] / running_max
        max_drawdown = float(drawdowns.max()) if len(drawdowns) > 0 else 0.0

        avg_daily_turnover = float(metrics_df["executed_turnover"].mean()) if n_days > 0 else None
        positive_days = (metrics_df["daily_return"] > 0).sum()
        win_rate = float(positive_days / n_days) if n_days > 0 else None

        summary_metrics = {
            "cumulative_return": round(cumulative_return, 10),
            "annualized_return": round(annualized_return, 10),
            "annualized_volatility": round(max(annualized_volatility, 0.0), 10),
            "sharpe_ratio": round(sharpe_ratio, 6) if sharpe_ratio is not None else None,
            "max_drawdown": round(max_drawdown, 8),
            "avg_daily_turnover": round(avg_daily_turnover, 8) if avg_daily_turnover is not None else None,
            "win_rate": round(win_rate, 6) if win_rate is not None else None,
        }

        # cr.md 8.63: the result copies the config's `price_source_binding` verbatim,
        # so its contract version follows the config's -- a v2 config produces a v2
        # result, whose schema accepts the partition-set shape the copy just made.
        contract_version = int(config.get("contract_version", 1) or 1)
        manifest = {
            "contract_version": contract_version,
            "schema_version": "1.0.0",
            "backtest_config_generation_id": config["generation_id"],
            "portfolio_definition_generation_id": portfolio_definition["generation_id"],
            "target_weight_bindings": [],
            "price_source_binding": config["price_source_binding"],
            "period_start": start_date,
            "period_end": end_date,
            "trading_days": max(n_days, 1),
            "equity_curve_artifact": {
                "file": "equity_curve.parquet", "checksum_sha256": "0" * 64,
                "row_count": len(equity_df), "columns": list(equity_df.columns),
                "dtypes": {c: str(equity_df[c].dtype) for c in equity_df.columns},
                "serialization_profile_id": "parquet-v1",
            },
            "daily_metrics_artifact": {
                "file": "daily_metrics.parquet", "checksum_sha256": "0" * 64,
                "row_count": len(metrics_df), "columns": list(metrics_df.columns),
                "dtypes": {c: str(metrics_df[c].dtype) for c in metrics_df.columns},
                "serialization_profile_id": "parquet-v1",
            },
            "fills_artifact": {
                "file": "fills.parquet", "checksum_sha256": "0" * 64,
                "row_count": len(fills_df), "columns": list(fills_df.columns),
                "dtypes": {c: str(fills_df[c].dtype) for c in fills_df.columns},
                "serialization_profile_id": "parquet-v1",
            },
            "summary_metrics": summary_metrics,
            "run_id": str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps({
                "backtest_config_generation_id": config["generation_id"],
                "portfolio_definition_generation_id": portfolio_definition["generation_id"],
                "period_start": start_date,
                "period_end": end_date,
                "summary_metrics": summary_metrics,
            }, sort_keys=True, separators=(",", ":")))),
            "created_at": "1970-01-01T00:00:00+00:00",
            "quality_report_checksum_sha256": "0" * 64,
            "generation_id": "0" * 64,
            "manifest_digest_sha256": "0" * 64,
        }

        artifacts = {"equity_curve": equity_df, "daily_metrics": metrics_df, "fills": fills_df}
        return manifest, artifacts

    @staticmethod
    def _fill_row(*, date: str, instrument: str, side: str,
                  target_shares: int, filled_shares: int,
                  gross_execution_price: float, net_execution_price: float,
                  commission_fee: float, stamp_duty_fee: float,
                  status: str) -> dict[str, Any]:
        return {
            "date": date, "instrument": instrument, "side": side,
            "target_shares": target_shares, "filled_shares": filled_shares,
            "gross_execution_price": gross_execution_price,
            "net_execution_price": net_execution_price,
            "commission_fee": commission_fee, "stamp_duty_fee": stamp_duty_fee,
            "status": status,
        }


class BacktestResultStore:
    """Publish and read immutable backtest result partitions."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.results_dir = self.root / "backtest_results"
        self.reviews_dir = self.root / "external_quality_reviews"

    def publish(
        self,
        manifest: dict[str, Any],
        artifacts: dict[str, pd.DataFrame],
        *,
        quality_decision: dict[str, Any],
        target_weight_generations: list[dict[str, str]],
    ) -> Path:
        """Publish backtest result partition atomically.

        The manifest arrives from ``BacktestEngine.run`` already stamped with the
        contract version -- the result copies the config's ``price_source_binding``
        verbatim, so its version follows the config's (cr.md 8.63).
        """
        manifest["target_weight_bindings"] = target_weight_generations
        contract_version = int(manifest.get("contract_version", 1) or 1)
        if contract_version == 5:
            from .dividend_tax import DomesticIndividualDividendTaxBook
            if DomesticIndividualDividendTaxBook.from_snapshot(
                manifest["terminal_dividend_tax_book_state"]
            ).snapshot() != manifest["terminal_dividend_tax_book_state"]:
                raise ContractError("v5 terminal dividend tax book state is not canonical")

        artifact_files = {
            "equity_curve": manifest["equity_curve_artifact"],
            "daily_metrics": manifest["daily_metrics_artifact"],
            "fills": manifest["fills_artifact"],
        }
        artifact_frames = {
            "equity_curve": artifacts["equity_curve"],
            "daily_metrics": artifacts["daily_metrics"],
            "fills": artifacts["fills"],
        }
        if contract_version in {4, 5}:
            artifact_files["corporate_actions"] = manifest["corporate_actions_artifact"]
            artifact_frames["corporate_actions"] = artifacts["corporate_actions"]
        if contract_version == 5:
            artifact_files["dividend_tax_ledger"] = manifest["dividend_tax_ledger_artifact"]
            artifact_frames["dividend_tax_ledger"] = artifacts["dividend_tax_ledger"]
        serialized: dict[str, bytes] = {}
        for key, meta in artifact_files.items():
            data, checksum = self._serialize(artifact_frames[key])
            serialized[key] = data
            meta["checksum_sha256"] = checksum

        schema_name = f"backtest_result_v{contract_version}" if contract_version in {2, 3, 4, 5} else "backtest_result"
        provisional_gen, _ = model_manifest_identities(
            {**manifest, "quality_report_checksum_sha256": "0" * 64,
             "generation_id": "0" * 64, "manifest_digest_sha256": "0" * 64},
            schema_name=schema_name,
        )

        quality_decision = resolve_subject_quality_decision(
            quality_decision, subject_generation_id=provisional_gen, subject_content_sha256=provisional_gen
        )
        bound_report, report_checksum = bind_reviewed_quality_decision(
            quality_decision,
            binding_type="backtest_result_v1",
            subject_generation_id=provisional_gen,
        )
        manifest["quality_report_checksum_sha256"] = report_checksum

        final_gen, digest = model_manifest_identities(
            {**manifest, "generation_id": "0" * 64, "manifest_digest_sha256": "0" * 64},
            schema_name=schema_name,
        )
        manifest["generation_id"] = final_gen
        manifest["manifest_digest_sha256"] = digest
        ModelContractLoader.validate(schema_name, manifest)

        partition = self.results_dir / f"result={final_gen}"
        if partition.exists():
            raise ContractError(f"backtest result already exists: {partition}")

        staging = partition.parent / f".staging_{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            for key, meta in artifact_files.items():
                (staging / meta["file"]).write_bytes(serialized[key])
            (staging / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True, indent=2) + "\n"
            )
            self.reviews_dir.mkdir(parents=True, exist_ok=True)
            review_path = self.reviews_dir / f"{report_checksum}.json"
            if not review_path.exists():
                review_path.write_text(json.dumps(bound_report, sort_keys=True, indent=2) + "\n")
            fsync_tree(staging)
            os.replace(staging, partition)
            fsync_dir(partition.parent)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return partition

    def read(self, result_generation_id: str) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
        """Read a backtest result partition with fail-closed verification."""
        partition = self.results_dir / f"result={result_generation_id}"
        manifest_path = partition / "manifest.json"
        if not manifest_path.is_file():
            raise ContractError(f"unpublished backtest result: {partition}")

        try:
            manifest = json.loads(manifest_path.read_text())
        except json.JSONDecodeError as exc:
            raise ContractError("malformed backtest result manifest") from exc

        # cr.md 8.63: validate against the manifest's own version -- the result
        # copies the config's `price_source_binding`, so a v2 config's result
        # carries the partition-set shape the v1 schema rejects.
        ModelContractLoader.validate(
            f"backtest_result_v{manifest['contract_version']}" if manifest.get("contract_version") in {2, 3, 4, 5} else "backtest_result",
            manifest,
        )
        if manifest["generation_id"] != result_generation_id:
            raise ContractError("backtest result generation mismatch on read")

        # Mechanical lineage validation: ordering, dedup, non-empty
        bindings = manifest.get("target_weight_bindings", [])
        if not bindings:
            raise ContractError("backtest result must have at least one target weight binding")
        dates_in_bindings = [b["decision_date"] for b in bindings]
        if dates_in_bindings != sorted(dates_in_bindings):
            raise ContractError("target_weight_bindings must be sorted by decision_date ascending")
        if len(dates_in_bindings) != len(set(dates_in_bindings)):
            raise ContractError("target_weight_bindings contain duplicate decision dates")
        if manifest["period_start"] > dates_in_bindings[0] or dates_in_bindings[-1] > manifest["period_end"]:
            raise ContractError("target weight bindings fall outside backtest period")

        checksum = manifest["quality_report_checksum_sha256"]
        review_path = self.reviews_dir / f"{checksum}.json"
        if not review_path.is_file():
            raise ContractError("backtest quality report unavailable")
        report = json.loads(review_path.read_text())
        ModelContractLoader.validate("model_quality_report", report)
        if report.get("binding_type") != "backtest_result_v1":
            raise ContractError("quality report binding type mismatch")
        if report.get("status") not in reviewed_allowed_statuses("backtest_result_v1"):
            raise ContractError("quality report rejects read")

        # cr.md 8.63: a result's contract version follows the config it reports on,
        # so validation and identity follow the manifest's own `contract_version`.
        manifest_version = manifest.get("contract_version", 1)
        schema_name = f"backtest_result_v{manifest_version}" if manifest_version in {2, 3, 4, 5} else "backtest_result"
        prov_gen, _ = model_manifest_identities(
            {**manifest, "quality_report_checksum_sha256": "0" * 64,
             "generation_id": "0" * 64, "manifest_digest_sha256": "0" * 64},
            schema_name=schema_name,
        )
        if report.get("bound_generation_id") != prov_gen:
            raise ContractError("quality report does not bind this generation")

        artifacts: dict[str, pd.DataFrame] = {}
        artifact_metas = [
            ("equity_curve", manifest["equity_curve_artifact"]),
            ("daily_metrics", manifest["daily_metrics_artifact"]),
            ("fills", manifest["fills_artifact"]),
        ]
        if manifest_version in {4, 5}:
            artifact_metas.append(("corporate_actions", manifest["corporate_actions_artifact"]))
        if manifest_version == 5:
            artifact_metas.append(("dividend_tax_ledger", manifest["dividend_tax_ledger_artifact"]))
        for key, meta in artifact_metas:
            file_path = partition / meta["file"]
            if not file_path.is_file():
                raise ContractError(f"missing artifact file: {meta['file']}")
            actual_checksum = file_sha256_bytes(file_path.read_bytes())
            if actual_checksum != meta["checksum_sha256"]:
                raise ContractError(f"tampered artifact prevents read: {meta['file']}")
            frame = pd.read_parquet(file_path)
            if len(frame) != meta["row_count"]:
                raise ContractError(f"artifact row count mismatch: {meta['file']}")
            if list(frame.columns) != meta["columns"]:
                raise ContractError(f"artifact column mismatch: {meta['file']}")
            if meta.get("serialization_profile_id") != "parquet-v1":
                raise ContractError(f"unsupported serialization profile: {meta.get('serialization_profile_id')}")
            for col_name, expected_dtype in meta.get("dtypes", {}).items():
                if col_name in frame.columns:
                    actual_dtype = str(frame[col_name].dtype)
                    if "float" in expected_dtype and "float" not in actual_dtype:
                        raise ContractError(f"dtype mismatch for {col_name} in {meta['file']}: expected {expected_dtype}, got {actual_dtype}")
                    elif "int" in expected_dtype and "int" not in actual_dtype:
                        raise ContractError(f"dtype mismatch for {col_name} in {meta['file']}: expected {expected_dtype}, got {actual_dtype}")
                    elif expected_dtype == "string" and "object" not in actual_dtype and "str" not in actual_dtype:
                        raise ContractError(f"dtype mismatch for {col_name} in {meta['file']}: expected string, got {actual_dtype}")
            artifacts[key] = frame

        if manifest_version == 5:
            from .dividend_tax import DomesticIndividualDividendTaxBook
            state = manifest["terminal_dividend_tax_book_state"]
            if DomesticIndividualDividendTaxBook.from_snapshot(state).snapshot() != state:
                raise ContractError("v5 terminal dividend tax book state is not canonical")
            ledger = artifacts["dividend_tax_ledger"]
            equity = artifacts["equity_curve"]
            summary = manifest["summary_metrics"]
            if (not bool(ledger["event"].isin(
                    ["sale_day_tax_accrual", "prior_session_tax_debit"]).all())
                    or abs(float(ledger["tax_cny"].sum()) - summary["total_dividend_tax_cny"]) > 1e-8
                    or abs(float(equity.iloc[-1]["dividend_tax_payable"])
                           - summary["terminal_dividend_tax_payable_cny"]) > 1e-8
                    or abs(float(equity.iloc[-1]["cash"] - equity.iloc[-1]["spendable_cash"])
                           - summary["terminal_dividend_tax_payable_cny"]) > 1e-8):
                raise ContractError("v5 dividend tax ledger and equity accounting disagree")

        return manifest, artifacts

    @staticmethod
    def _serialize(frame: pd.DataFrame) -> tuple[bytes, str]:
        sort_cols = [c for c in ["date", "instrument"] if c in frame.columns]
        if sort_cols:
            frame = frame.sort_values(sort_cols, kind="mergesort")
        table = arrow.Table.from_pandas(frame.reset_index(drop=True), preserve_index=False)
        sink = arrow.BufferOutputStream()
        parquet.write_table(table, sink, compression="snappy")
        artifact = sink.getvalue().to_pybytes()
        return artifact, file_sha256_bytes(artifact)
