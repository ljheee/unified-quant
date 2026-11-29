"""Paper v4 planning and execution through the shared deterministic kernel."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Callable, Collection, Mapping

import pandas as pd

from ..contracts.model_layer import ModelContractLoader, sha256_json
from ..errors import ContractError
from .kernel import (
    ExecutionAccountContext,
    ExecutionModel,
    ExecutionQuote,
    ExecutionRequest,
    execute_requests,
    floor_to_lot,
    quote_execution,
)


class PaperExecutionKernelV4:
    """Build execution-open-sized plans and execute them with partial fills."""

    REQUIRED_MARKET_COLUMNS = {
        "instrument", "open", "high", "low", "close", "volume",
        "status", "limit_up", "limit_down",
    }
    PLAN_COLUMNS = [
        "instrument", "side", "requested_quantity", "limit_price", "order_type",
        "reason", "planning_constraints", "target_delta_shares",
        "sellable_quantity", "previous_quantity", "target_quantity",
        "previous_volume", "order_state", "plan_sequence",
    ]
    PLAN_DTYPES = {
        "instrument": "string", "side": "string", "requested_quantity": "int64",
        "limit_price": "float64", "order_type": "string", "reason": "string",
        "planning_constraints": "string", "target_delta_shares": "int64",
        "sellable_quantity": "int64", "previous_quantity": "int64",
        "target_quantity": "int64", "previous_volume": "float64",
        "order_state": "string", "plan_sequence": "int64",
    }
    RESULT_COLUMNS = [
        "instrument", "side", "order_state", "reject_reason",
        "filled_quantity", "requested_quantity", "gross_price", "net_price",
        "gross_amount", "net_cash_amount", "commission_fee", "transfer_fee",
        "stamp_duty_fee", "total_fee", "impact_bps", "slippage_cost",
        "impact_cost", "liquidity_cap_quantity", "participation_rate",
        "constraint_reasons", "plan_sequence", "decision_date", "execution_date",
    ]
    RESULT_DTYPES = {
        "instrument": "string", "side": "string", "order_state": "string",
        "reject_reason": "string", "filled_quantity": "int64",
        "requested_quantity": "int64", "gross_price": "float64",
        "net_price": "float64", "gross_amount": "float64",
        "net_cash_amount": "float64", "commission_fee": "float64",
        "transfer_fee": "float64", "stamp_duty_fee": "float64",
        "total_fee": "float64", "impact_bps": "float64",
        "slippage_cost": "float64", "impact_cost": "float64",
        "liquidity_cap_quantity": "int64", "participation_rate": "float64",
        "constraint_reasons": "string", "plan_sequence": "int64",
        "decision_date": "datetime64[ns]", "execution_date": "datetime64[ns]",
    }

    def plan(
        self,
        config: Mapping[str, Any],
        target_weights: pd.DataFrame,
        *,
        holdings: list[Mapping[str, Any]],
        opening_cash: float,
        decision_nav: float,
        decision_prices: Mapping[str, Mapping[str, Any]],
        decision_market: Mapping[str, Mapping[str, Any]],
        execution_market: Mapping[str, Mapping[str, Any]],
        execution_facts: Mapping[str, Mapping[str, Any]],
        suspended: Collection[str] = (),
    ) -> pd.DataFrame:
        self._validate_config(config)
        model = ExecutionModel.from_paper_v4_config(config)
        self._validate_targets(target_weights)
        if not math.isfinite(opening_cash) or opening_cash < 0:
            raise ContractError("v4 paper opening cash must be finite and nonnegative")
        if not math.isfinite(decision_nav) or decision_nav <= 0:
            raise ContractError("v4 paper decision NAV must be finite and positive")
        by_holding = self._holdings(holdings)
        for instrument in by_holding:
            close = self._positive(
                (decision_prices.get(instrument) or {}).get("close")
            )
            if close is None:
                raise ContractError(
                    f"v4 paper planning lacks decision close for {instrument}"
                )
        target_by_instrument = {
            str(row.instrument): float(row.weight)
            for row in target_weights[["instrument", "weight"]].itertuples(index=False)
        }
        instruments = sorted(set(target_by_instrument) | set(by_holding))
        provisional: list[dict[str, Any]] = []
        for instrument in instruments:
            fact = execution_facts.get(instrument, {})
            holding = by_holding.get(instrument)
            previous = int(holding["quantity"]) if holding else 0
            sellable = (
                previous - int(holding["buy_locked_quantity"])
                if holding else 0
            )
            target_weight = target_by_instrument.get(instrument, 0.0)
            execution_bar = execution_market.get(instrument) or {}
            sizing_price = self._positive(execution_bar.get("open"))
            if sizing_price is None:
                sizing_price = self._positive(
                    (decision_prices.get(instrument) or {}).get("close")
                )
            if sizing_price is None:
                raise ContractError(
                    f"v4 paper planning lacks a positive sizing price for {instrument}"
                )
            buy_lot = self._lot(fact.get("buy_lot"), label="buy_lot")
            sell_lot = self._lot(fact.get("sell_lot"), label="sell_lot")
            target_quantity = floor_to_lot(
                target_weight * decision_nav / sizing_price,
                buy_lot,
            )
            target_delta = target_quantity - previous
            if target_delta > 0:
                side = "buy"
                requested = floor_to_lot(target_delta, buy_lot)
                minute = self._nonnegative_int(
                    fact.get("min_buy_shares"), label="min_buy_shares"
                )
                if requested < minute:
                    requested = 0
                lot = buy_lot
            elif target_delta < 0:
                side = "sell"
                lot = sell_lot
                requested = floor_to_lot(
                    min(previous, abs(target_delta)),
                    sell_lot,
                )
                if (
                    config["quantity_policy"]["minimum_holding_rule"]
                    == "preserve_one_lot"
                    and 0 < previous - requested < buy_lot
                ):
                    requested = max(previous - buy_lot, 0)
            else:
                continue
            limit_key = "limit_up" if side == "buy" else "limit_down"
            limit_price = self._positive(fact.get(limit_key))
            if limit_price is None:
                limit_price = self._positive(
                    (execution_bar.get("limit_up")
                     if side == "buy" else execution_bar.get("limit_down"))
                )
            if limit_price is None:
                limit_price = sizing_price
            previous_volume = (
                self._nonnegative(
                    (decision_market.get(instrument) or {}).get("volume")
                )
                or 0.0
            )
            provisional.append({
                "instrument": instrument,
                "side": side,
                "requested_quantity": int(requested),
                "limit_price": float(limit_price),
                "order_type": "limit",
                "reason": (
                    "target_rebalance" if requested > 0 else "cash_residual"
                ),
                "target_delta_shares": int(target_delta),
                "sellable_quantity": int(max(sellable, 0)),
                "previous_quantity": int(previous),
                "target_quantity": int(target_quantity),
                "previous_volume": float(previous_volume),
                "order_state": "planned",
                "_lot": int(lot),
                "_min_buy": int(
                    self._nonnegative_int(
                        fact.get("min_buy_shares"), label="min_buy_shares"
                    )
                ),
            })
        provisional.sort(
            key=lambda row: (
                0 if row["side"] == "sell" else 1,
                row["instrument"],
            )
        )
        requests: list[ExecutionRequest] = []
        for row in provisional:
            instrument = row["instrument"]
            bar = execution_market.get(instrument) or {}
            fact = execution_facts.get(instrument, {})
            has_limit = bool(fact.get("has_price_limit", False))
            requests.append(ExecutionRequest(
                instrument=instrument,
                side=row["side"],
                requested_quantity=row["requested_quantity"],
                gross_price=self._positive(bar.get("open")),
                previous_volume=row["previous_volume"],
                lot=row["_lot"],
                minimum_buy_shares=row["_min_buy"],
                sellable_quantity=row["sellable_quantity"],
                suspended=(
                    instrument in set(suspended)
                    or bool(fact.get("suspended", False))
                    or str(bar.get("status", "")) != "trading"
                ),
                has_price_limit=has_limit,
                limit_up=self._positive(fact.get("limit_up")),
                limit_down=self._positive(fact.get("limit_down")),
                odd_lot_liquidation=(
                    row["side"] == "sell"
                    and row["requested_quantity"] == row["previous_quantity"]
                    and row["requested_quantity"] % row["_lot"] != 0
                ),
            ))
        planned_fills, _, _ = execute_requests(
            model,
            requests,
            holdings={
                name: int(holding["quantity"])
                for name, holding in by_holding.items()
            },
            opening_cash=float(opening_cash),
        )
        rows: list[dict[str, Any]] = []
        for sequence, (row, fill) in enumerate(
            zip(provisional, planned_fills), start=1
        ):
            constraints = ",".join(fill.constraint_reasons)
            rows.append({
                "instrument": row["instrument"],
                "side": row["side"],
                # Cash clipping is an execution outcome, not a rewrite of target
                # intent. Keep the requested quantity so the result preserves
                # both sides of the budget difference and reconciles with the
                # canonical backtest order intent.
                "requested_quantity": int(row["requested_quantity"]),
                "limit_price": row["limit_price"],
                "order_type": "limit",
                "reason": (
                    "target_rebalance"
                    if fill.filled_quantity > 0
                    else "cash_residual"
                ),
                "planning_constraints": constraints,
                "target_delta_shares": row["target_delta_shares"],
                "sellable_quantity": row["sellable_quantity"],
                "previous_quantity": row["previous_quantity"],
                "target_quantity": row["target_quantity"],
                "previous_volume": row["previous_volume"],
                "order_state": "planned",
                "plan_sequence": sequence,
            })
        return pd.DataFrame(rows, columns=self.PLAN_COLUMNS).astype(self.PLAN_DTYPES)

    def execute(
        self,
        config: Mapping[str, Any],
        plan_frame: pd.DataFrame,
        *,
        holdings: list[Mapping[str, Any]],
        opening_cash: float,
        decision_market: Mapping[str, Mapping[str, Any]],
        execution_market: Mapping[str, Mapping[str, Any]],
        execution_facts: Mapping[str, Mapping[str, Any]],
        suspended: Collection[str] = (),
        projected_nav_allowed: (
            Callable[
                [
                    ExecutionRequest,
                    int,
                    ExecutionQuote,
                    ExecutionAccountContext,
                ],
                tuple[bool, str],
            ]
            | None
        ) = None,
    ) -> tuple[pd.DataFrame, list[dict[str, Any]], float]:
        self._validate_config(config)
        model = ExecutionModel.from_paper_v4_config(config)
        self._validate_plan(plan_frame)
        by_holding = self._holdings(holdings)
        requests: list[ExecutionRequest] = []
        for row in plan_frame.to_dict("records"):
            instrument = str(row["instrument"])
            fact = execution_facts.get(instrument, {})
            bar = execution_market.get(instrument) or {}
            is_suspended = (
                instrument in set(suspended)
                or bool(fact.get("suspended", False))
                or str(bar.get("status", "")) != "trading"
            )
            has_limit = bool(fact.get("has_price_limit", False))
            previous_quantity = int(
                by_holding.get(instrument, {}).get("quantity", 0)
            )
            buy_locked = int(
                by_holding.get(instrument, {}).get("buy_locked_quantity", 0)
            )
            requested = int(row["requested_quantity"])
            lot = self._lot(
                fact.get("buy_lot" if row["side"] == "buy" else "sell_lot"),
                label="execution lot",
            )
            requests.append(ExecutionRequest(
                instrument=instrument,
                side=str(row["side"]),
                requested_quantity=requested,
                gross_price=self._positive(bar.get("open")),
                previous_volume=self._nonnegative(
                    (decision_market.get(instrument) or {}).get("volume")
                ) or 0.0,
                lot=lot,
                minimum_buy_shares=self._nonnegative_int(
                    fact.get("min_buy_shares"), label="min_buy_shares"
                ),
                sellable_quantity=max(previous_quantity - buy_locked, 0),
                suspended=is_suspended,
                has_price_limit=has_limit,
                limit_up=self._positive(fact.get("limit_up")),
                limit_down=self._positive(fact.get("limit_down")),
                odd_lot_liquidation=(
                    row["side"] == "sell"
                    and requested == previous_quantity
                    and requested % lot != 0
                ),
            ))
        limits = config["execution_model"]["projected_nav_constraints"]

        def projected_guard(
            request: ExecutionRequest,
            shares: int,
            quote: ExecutionQuote,
            account: ExecutionAccountContext,
        ) -> tuple[bool, str]:
            if projected_nav_allowed is not None:
                preliminary = projected_nav_allowed(
                    request, shares, quote, account
                )
                if not preliminary[0]:
                    return preliminary
            if request.side != "buy":
                return True, ""
            gross_price = float(request.gross_price or 0.0)
            position_values: dict[str, float] = {}
            industries: dict[str, str] = {}
            for instrument, quantity in account.holdings.items():
                if quantity <= 0:
                    continue
                price = self._positive(
                    (execution_market.get(instrument) or {}).get("open")
                )
                if price is None:
                    price = self._positive(
                        (execution_facts.get(instrument) or {}).get(
                            "raw_previous_close"
                        )
                    )
                if price is None:
                    raise ContractError(
                        f"projected NAV lacks an open price for {instrument}"
                    )
                position_values[instrument] = quantity * price
                industry = (execution_facts.get(instrument) or {}).get("industry")
                if isinstance(industry, str) and industry:
                    industries[instrument] = industry
            position_values[request.instrument] = (
                position_values.get(request.instrument, 0.0)
                + shares * gross_price
            )
            after_cash = account.cash - quote.cash_value
            after_nav = (
                account.cash
                + sum(
                    quantity * (
                        self._positive(
                            (execution_market.get(instrument) or {}).get(
                                "open"
                            )
                        )
                        or self._positive(
                            (execution_facts.get(instrument) or {}).get(
                                "raw_previous_close"
                            )
                        )
                        or 0.0
                    )
                    for instrument, quantity in account.holdings.items()
                )
                - quote.cash_value
                + shares * gross_price
            )
            if after_nav <= 0:
                return False, "projected_nav"
            if any(
                value > float(limits["max_single_weight"]) * after_nav + 1e-9
                for value in position_values.values()
            ):
                return False, "single_name_projected_nav"
            maximum_industry = limits["max_industry_weight"]
            if maximum_industry is not None:
                request_industry = (
                    execution_facts.get(request.instrument) or {}
                ).get("industry")
                if not isinstance(request_industry, str) or not request_industry:
                    raise ContractError(
                        "projected industry cap requires an industry for the buy"
                    )
                industries[request.instrument] = request_industry
                if set(position_values) - set(industries):
                    raise ContractError(
                        "projected industry cap requires industries for all holdings"
                    )
                industry_values: dict[str, float] = defaultdict(float)
                for instrument, value in position_values.items():
                    industry_values[industries[instrument]] += value
                if any(
                    value > float(maximum_industry) * after_nav + 1e-9
                    for value in industry_values.values()
                ):
                    return False, "industry_projected_nav"
            if (
                after_cash + 1e-9
                < float(limits["cash_reserve"]) * after_nav
            ):
                return False, "cash_reserve_projected_nav"
            return True, ""

        fills, closing, cash = execute_requests(
            model,
            requests,
            holdings={
                name: int(holding["quantity"])
                for name, holding in by_holding.items()
            },
            opening_cash=float(opening_cash),
            projected_nav_allowed=projected_guard,
        )
        rows: list[dict[str, Any]] = []
        transition_events: list[dict[str, Any]] = []
        for sequence, fill in enumerate(fills, start=1):
            quote = fill.quote
            reasons = fill.constraint_reasons
            row = {
                "instrument": fill.request.instrument,
                "side": fill.request.side,
                "order_state": fill.order_state,
                "reject_reason": reasons[0] if reasons else "none",
                "filled_quantity": fill.filled_quantity,
                "requested_quantity": fill.request.requested_quantity,
                "gross_price": quote.gross_price,
                "net_price": quote.net_price,
                "gross_amount": quote.gross_notional,
                "net_cash_amount": (
                    -quote.cash_value
                    if fill.request.side == "buy"
                    else quote.cash_value
                ),
                "commission_fee": quote.commission_fee,
                "transfer_fee": quote.transfer_fee,
                "stamp_duty_fee": quote.stamp_duty_fee,
                "total_fee": quote.total_fee,
                "impact_bps": quote.impact_bps,
                "slippage_cost": quote.slippage_cost,
                "impact_cost": quote.impact_cost,
                "liquidity_cap_quantity": fill.liquidity_cap_quantity,
                "participation_rate": (
                    fill.filled_quantity / fill.request.previous_volume
                    if fill.request.previous_volume > 0 else 0.0
                ),
                "constraint_reasons": ",".join(reasons),
                "plan_sequence": sequence,
                "decision_date": pd.Timestamp(config["decision_date"]),
                "execution_date": pd.Timestamp(config["execution_date"]),
            }
            rows.append(row)
            transition_events.append({
                "instrument": fill.request.instrument,
                "side": fill.request.side,
                "filled_quantity": fill.filled_quantity,
                "price": quote.net_price,
                "fee_amount": quote.total_fee,
                "net_amount": (
                    -quote.cash_value
                    if fill.request.side == "buy"
                    else quote.cash_value
                ),
                "order_state": fill.order_state,
            })
        return (
            pd.DataFrame(rows, columns=self.RESULT_COLUMNS).astype(self.RESULT_DTYPES),
            transition_events,
            cash,
        )

    @staticmethod
    def aggregate_reconciliation(
        target_weights: pd.DataFrame,
        plan_frame: pd.DataFrame,
        result_frame: pd.DataFrame,
        input_holdings: list[Mapping[str, Any]],
    ) -> dict[str, Any]:
        plan = plan_frame.copy()
        result = result_frame.copy()
        by_sequence = {
            int(row.plan_sequence): row
            for row in result.itertuples(index=False)
        }
        unfilled: dict[str, int] = defaultdict(int)
        rejected: dict[str, int] = defaultdict(int)
        for row in plan.to_dict("records"):
            sequence = int(row["plan_sequence"])
            event = by_sequence[sequence]
            delta = int(row["target_delta_shares"])
            filled = int(event.filled_quantity)
            actual_delta = filled if row["side"] == "buy" else -filled
            residual = abs(delta - actual_delta)
            if residual:
                reasons = str(event.constraint_reasons).split(",")
                reason = reasons[0] if reasons and reasons[0] else "unfilled"
                unfilled[reason] += residual
            if int(event.requested_quantity) and filled < int(event.requested_quantity):
                rejected[str(event.reject_reason)] += (
                    int(event.requested_quantity) - filled
                )
        buy_mask = result["side"].eq("buy")
        sell_mask = result["side"].eq("sell")
        return {
            "target_instrument_count": int(len(target_weights)),
            "target_total_stock_weight": float(
                pd.to_numeric(target_weights["weight"]).sum()
            ),
            "planned_buy_quantity": int(
                plan.loc[plan["side"].eq("buy"), "requested_quantity"].sum()
            ),
            "planned_sell_quantity": int(
                plan.loc[plan["side"].eq("sell"), "requested_quantity"].sum()
            ),
            "planned_buy_notional": float(
                (
                    plan.loc[plan["side"].eq("buy"), "requested_quantity"]
                    * plan.loc[plan["side"].eq("buy"), "limit_price"]
                ).sum()
            ),
            "planned_sell_notional": float(
                (
                    plan.loc[plan["side"].eq("sell"), "requested_quantity"]
                    * plan.loc[plan["side"].eq("sell"), "limit_price"]
                ).sum()
            ),
            "filled_buy_quantity": int(
                result.loc[buy_mask, "filled_quantity"].sum()
            ),
            "filled_sell_quantity": int(
                result.loc[sell_mask, "filled_quantity"].sum()
            ),
            "filled_buy_gross_amount": float(
                result.loc[buy_mask, "gross_amount"].sum()
            ),
            "filled_sell_gross_amount": float(
                result.loc[sell_mask, "gross_amount"].sum()
            ),
            "total_fee_amount": float(result["total_fee"].sum()),
            "net_cash_movement": float(result["net_cash_amount"].sum()),
            "rejected_quantity_by_reason": dict(sorted(rejected.items())),
            "unfilled_target_quantity_by_reason": dict(sorted(unfilled.items())),
        }

    @staticmethod
    def _validate_config(config: Mapping[str, Any]) -> None:
        ModelContractLoader.validate("execution_config", dict(config))
        if (
            config.get("contract_version") != 4
            or config.get("mode") != "paper"
            or config.get("market") != "cn_a"
        ):
            raise ContractError("paper v4 kernel requires a cn_a execution-config v4")
        if (
            config["quantity_policy"]["sell_before_buy"] is not True
            or config["quantity_policy"]["partial_fills"] is not True
        ):
            raise ContractError("paper v4 requires sell-before-buy and partial fills")

    @staticmethod
    def _validate_targets(target_weights: pd.DataFrame) -> None:
        if not isinstance(target_weights, pd.DataFrame) or not {
            "instrument", "weight"
        } <= set(target_weights):
            raise ContractError("v4 target weights require instrument and weight")
        if target_weights["instrument"].duplicated().any():
            raise ContractError("v4 target weights contain duplicate instruments")
        values = pd.to_numeric(target_weights["weight"], errors="coerce")
        if (
            values.isna().any()
            or not (values >= 0).all()
            or values.sum() > 1 + 1e-9
        ):
            raise ContractError("v4 target weights are invalid")

    def _validate_plan(self, frame: pd.DataFrame) -> None:
        if not isinstance(frame, pd.DataFrame) or frame.columns.tolist() != self.PLAN_COLUMNS:
            raise ContractError("v4 paper order plan column contract mismatch")
        if frame.empty:
            return
        typed = frame.astype(self.PLAN_DTYPES)
        if typed["plan_sequence"].tolist() != list(range(1, len(typed) + 1)):
            raise ContractError("v4 paper plan sequence is not canonical")
        if not typed["side"].isin(["buy", "sell"]).all():
            raise ContractError("v4 paper plan has an invalid side")
        if not typed["order_state"].eq("planned").all():
            raise ContractError("v4 paper plan contains a non-planned order")
        if (typed["requested_quantity"] < 0).any():
            raise ContractError("v4 paper plan contains a negative quantity")
        sells = typed.loc[typed["side"].eq("sell"), "plan_sequence"].tolist()
        buys = typed.loc[typed["side"].eq("buy"), "plan_sequence"].tolist()
        if sells and buys and max(sells) > min(buys):
            raise ContractError("v4 paper plan does not sequence sells before buys")

    @staticmethod
    def _holdings(holdings: list[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        result = {str(row["instrument"]): dict(row) for row in holdings}
        if len(result) != len(holdings):
            raise ContractError("v4 paper holdings contain duplicate instruments")
        for row in result.values():
            quantity = int(row["quantity"])
            locked = int(row["buy_locked_quantity"])
            if quantity < 0 or locked < 0 or locked > quantity:
                raise ContractError("v4 paper holdings contain invalid quantities")
        return result

    @staticmethod
    def _positive(value: Any) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number > 0 else None

    @staticmethod
    def _nonnegative(value: Any) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number >= 0 else None

    @staticmethod
    def _lot(value: Any, *, label: str) -> int:
        if type(value) is not int or value <= 0:
            raise ContractError(f"v4 paper {label} must be a positive integer")
        return value

    @staticmethod
    def _nonnegative_int(value: Any, *, label: str) -> int:
        if type(value) is not int or value < 0:
            raise ContractError(f"v4 paper {label} must be a nonnegative integer")
        return value
