"""Deterministic CN-A execution arithmetic shared by paper and backtests.

The kernel is deliberately state-light. It owns price/capacity/fee arithmetic and
the order-state decision, while callers retain portfolio, company-action and risk
accounting. Versioned paper stores keep their historical all-or-none behavior;
the v4 execution model opts into participation caps, partial fills, slippage,
impact and cash clipping through this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
import math
from typing import Any, Callable, Mapping, Sequence

from ..errors import ContractError


def half_up(value: float, precision: int = 2) -> float:
    """Round a finite monetary value with deterministic half-up arithmetic."""
    if not math.isfinite(value):
        raise ContractError("execution fee arithmetic is not finite")
    if type(precision) is not int or not 0 <= precision <= 8:
        raise ContractError("execution currency precision is invalid")
    quantum = Decimal(1).scaleb(-precision)
    with localcontext() as context:
        context.prec = 400
        return float(
            Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP)
        )


def floor_to_lot(value: float, lot: int) -> int:
    if (
        not math.isfinite(value)
        or value < 0
        or type(lot) is not int
        or lot <= 0
    ):
        raise ContractError("execution share arithmetic is invalid")
    return int(value // lot) * lot


def bounded_quantity(
    maximum: int,
    lot: int,
    allowed: Callable[[int], bool],
) -> int:
    """Return the largest lot-aligned quantity not above ``maximum``."""
    if type(maximum) is not int or maximum < 0:
        raise ContractError("execution maximum quantity is invalid")
    if type(lot) is not int or lot <= 0:
        raise ContractError("execution lot is invalid")
    low, high = 0, maximum // lot
    while low < high:
        middle = (low + high + 1) // 2
        if allowed(middle * lot):
            low = middle
        else:
            high = middle - 1
    return low * lot


@dataclass(frozen=True)
class ExecutionModel:
    partial_fills: bool
    sell_before_buy: bool
    cash_clipping: bool
    volume_participation_cap: float
    fill_rate_multiplier: float
    buy_commission_bps: float
    sell_commission_bps: float
    transfer_fee_bps: float
    stamp_duty_bps: float
    minimum_commission_cny: float
    currency_precision: int
    slippage_bps: float
    impact_type: str
    impact_coefficient_bps: float
    impact_maximum_bps: float

    def validate(self) -> None:
        numeric_nonnegative = (
            self.buy_commission_bps,
            self.sell_commission_bps,
            self.transfer_fee_bps,
            self.stamp_duty_bps,
            self.minimum_commission_cny,
            self.slippage_bps,
            self.impact_coefficient_bps,
            self.impact_maximum_bps,
        )
        if any(not math.isfinite(float(value)) or value < 0 for value in numeric_nonnegative):
            raise ContractError("execution model rates and costs must be finite and nonnegative")
        if not math.isfinite(self.volume_participation_cap) or not (
            0 < self.volume_participation_cap <= 1
        ):
            raise ContractError("execution volume participation cap must be in (0, 1]")
        if not math.isfinite(self.fill_rate_multiplier) or not (
            0 < self.fill_rate_multiplier <= 1
        ):
            raise ContractError("execution fill-rate multiplier must be in (0, 1]")
        if self.impact_type not in {"linear", "square_root"}:
            raise ContractError("execution impact model must be linear or square_root")
        if self.slippage_bps + self.impact_maximum_bps >= 10000:
            raise ContractError("slippage plus maximum impact must remain below 10000 bps")
        if type(self.partial_fills) is not bool or type(self.sell_before_buy) is not bool:
            raise ContractError("execution partial-fill and sell-before-buy flags must be boolean")
        if type(self.cash_clipping) is not bool:
            raise ContractError("execution cash-clipping flag must be boolean")
        if type(self.currency_precision) is not int or not 0 <= self.currency_precision <= 8:
            raise ContractError("execution currency precision is invalid")

    @classmethod
    def from_backtest_config(cls, config: Mapping[str, Any]) -> "ExecutionModel":
        costs = config["cost_model"]
        execution = config["execution_model"]
        impact = costs["impact_model"]
        model = cls(
            partial_fills=True,
            sell_before_buy=True,
            cash_clipping=True,
            volume_participation_cap=float(execution["volume_participation_cap"]),
            fill_rate_multiplier=float(execution["fill_rate_multiplier"]),
            buy_commission_bps=float(costs["commission_bps"]),
            sell_commission_bps=float(costs["commission_bps"]),
            transfer_fee_bps=0.0,
            stamp_duty_bps=float(costs["stamp_duty_bps"]),
            minimum_commission_cny=float(costs["minimum_commission_cny"]),
            currency_precision=2,
            slippage_bps=float(costs["slippage_bps"]),
            impact_type=str(impact["type"]),
            impact_coefficient_bps=float(impact["coefficient_bps"]),
            impact_maximum_bps=float(impact["maximum_bps"]),
        )
        model.validate()
        return model

    @classmethod
    def from_paper_v4_config(cls, config: Mapping[str, Any]) -> "ExecutionModel":
        if config.get("contract_version") != 4:
            raise ContractError("paper execution kernel requires an execution-config v4")
        execution = config["execution_model"]
        quantity = config["quantity_policy"]
        fees = config["fee_policy"]
        impact = execution["impact_model"]
        model = cls(
            partial_fills=quantity["partial_fills"],
            sell_before_buy=quantity["sell_before_buy"],
            cash_clipping=(
                quantity["insufficient_cash_policy"] == "round_down_to_lot"
            ),
            volume_participation_cap=float(execution["volume_participation_cap"]),
            fill_rate_multiplier=float(execution["fill_rate_multiplier"]),
            buy_commission_bps=float(fees["buy_commission_rate"]) * 10000,
            sell_commission_bps=float(fees["sell_commission_rate"]) * 10000,
            transfer_fee_bps=float(fees["transfer_fee_rate"]) * 10000,
            stamp_duty_bps=float(fees["sell_stamp_tax_rate"]) * 10000,
            minimum_commission_cny=float(fees["minimum_commission"]),
            currency_precision=int(fees["currency_precision"]),
            slippage_bps=float(execution["slippage_bps"]),
            impact_type=str(impact["type"]),
            impact_coefficient_bps=float(impact["coefficient_bps"]),
            impact_maximum_bps=float(impact["maximum_bps"]),
        )
        model.validate()
        return model


@dataclass(frozen=True)
class ExecutionQuote:
    side: str
    shares: int
    gross_price: float
    net_price: float
    gross_notional: float
    net_notional: float
    commission_fee: float
    transfer_fee: float
    stamp_duty_fee: float
    total_fee: float
    impact_bps: float
    slippage_cost: float
    impact_cost: float
    cash_value: float


@dataclass(frozen=True)
class ExecutionRequest:
    instrument: str
    side: str
    requested_quantity: int
    gross_price: float | None
    previous_volume: float
    lot: int
    minimum_buy_shares: int
    sellable_quantity: int
    suspended: bool = False
    has_price_limit: bool = False
    limit_up: float | None = None
    limit_down: float | None = None
    odd_lot_liquidation: bool = False


@dataclass(frozen=True)
class ExecutionFill:
    request: ExecutionRequest
    order_state: str
    filled_quantity: int
    liquidity_cap_quantity: int
    quote: ExecutionQuote
    constraint_reasons: tuple[str, ...]
    cash_after: float


@dataclass(frozen=True)
class ExecutionAccountContext:
    cash: float
    holdings: Mapping[str, int]


def execute_requests(
    model: ExecutionModel,
    requests: Sequence[ExecutionRequest],
    *,
    holdings: Mapping[str, int],
    opening_cash: float,
    allowed_quantity: (
        Callable[[ExecutionRequest, int], tuple[int, str | None]] | None
    ) = None,
    projected_nav_allowed: (
        Callable[
            [ExecutionRequest, int, ExecutionQuote, ExecutionAccountContext],
            tuple[bool, str],
        ]
        | None
    ) = None,
) -> tuple[list[ExecutionFill], dict[str, int], float]:
    """Execute one session with sells first and deterministic lot clipping.

    ``allowed_quantity`` may further reduce a request (for example a risk gate).
    ``projected_nav_allowed`` is evaluated after participation/cash clipping and
    can reject or resize via the same lot-aligned binary search callback. Both
    hooks are pure: the kernel decides state and account mutation.
    """
    model.validate()
    if not model.sell_before_buy:
        raise ContractError("shared execution kernel requires sell-before-buy")
    if not math.isfinite(opening_cash) or opening_cash < 0:
        raise ContractError("opening cash must be finite and nonnegative")
    available = {str(name): int(quantity) for name, quantity in holdings.items()}
    if any(quantity < 0 for quantity in available.values()):
        raise ContractError("execution holdings must be nonnegative")
    cash = float(opening_cash)
    ordered = sorted(
        enumerate(requests),
        key=lambda item: (0 if item[1].side == "sell" else 1, item[0]),
    )
    fills_by_index: dict[int, ExecutionFill] = {}
    for original_index, request in ordered:
        if request.side not in {"buy", "sell"}:
            raise ContractError("execution request has an invalid side")
        if (
            not isinstance(request.instrument, str)
            or not request.instrument
            or type(request.requested_quantity) is not int
            or request.requested_quantity < 0
            or type(request.lot) is not int
            or request.lot <= 0
            or type(request.minimum_buy_shares) is not int
            or request.minimum_buy_shares < 0
            or request.minimum_buy_shares % request.lot
            or type(request.sellable_quantity) is not int
            or request.sellable_quantity < 0
            or type(request.suspended) is not bool
            or type(request.has_price_limit) is not bool
            or type(request.odd_lot_liquidation) is not bool
        ):
            raise ContractError("execution request is malformed")
        requested = request.requested_quantity
        reasons: list[str] = []
        cap = 0
        actual = 0
        quote = quote_execution(
            model,
            side=request.side,
            shares=0,
            gross_price=(
                request.gross_price
                if request.gross_price is not None
                and math.isfinite(float(request.gross_price))
                and request.gross_price > 0
                else 0.0
            ),
            previous_volume=request.previous_volume,
        )
        if requested <= 0:
            reasons.append("quantity")
        elif request.suspended:
            reasons.append("suspended")
        elif (
            request.gross_price is None
            or not math.isfinite(float(request.gross_price))
            or float(request.gross_price) <= 0
        ):
            reasons.append("no_market_data")
        elif request.has_price_limit and (
            request.limit_up is None
            or request.limit_down is None
            or not math.isfinite(float(request.limit_up))
            or not math.isfinite(float(request.limit_down))
            or float(request.limit_up) <= 0
            or float(request.limit_down) <= 0
            or float(request.limit_down) > float(request.limit_up)
        ):
            reasons.append("price")
        else:
            gross_price = float(request.gross_price)
            if request.has_price_limit:
                if request.side == "buy" and gross_price >= float(request.limit_up):
                    reasons.append("limit_up")
                if request.side == "sell" and gross_price <= float(request.limit_down):
                    reasons.append("limit_down")
            if not reasons:
                cap = participation_capacity(
                    model,
                    previous_volume=request.previous_volume,
                    lot=request.lot,
                    requested_quantity=requested,
                    odd_lot_liquidation=request.odd_lot_liquidation,
                )
                actual = min(requested, cap)
                if actual < requested:
                    reasons.append("participation")
                    if not model.partial_fills:
                        actual = 0
                if request.side == "sell":
                    if not request.odd_lot_liquidation:
                        actual = floor_to_lot(actual, request.lot)
                    if actual > request.sellable_quantity:
                        reasons.append("t1_not_sellable")
                        actual = floor_to_lot(
                            min(actual, request.sellable_quantity),
                            request.lot,
                        )
                if actual and allowed_quantity is not None:
                    allowed, reason = allowed_quantity(request, int(actual))
                    if type(allowed) is not int or allowed < 0 or allowed > actual:
                        raise ContractError(
                            "allowed-quantity hook returned a quantity outside the request"
                        )
                    if allowed < actual:
                        reasons.append(reason or "risk_resize")
                        actual = floor_to_lot(allowed, request.lot)
                if actual and projected_nav_allowed is not None:
                    def projected(shares: int) -> bool:
                        candidate = quote_execution(
                            model,
                            side=request.side,
                            shares=shares,
                            gross_price=gross_price,
                            previous_volume=request.previous_volume,
                        )
                        return projected_nav_allowed(
                            request,
                            shares,
                            candidate,
                            ExecutionAccountContext(cash, dict(available)),
                        )[0]

                    candidate_quote = quote_execution(
                        model,
                        side=request.side,
                        shares=actual,
                        gross_price=gross_price,
                        previous_volume=request.previous_volume,
                    )
                    allowed, reason = projected_nav_allowed(
                        request,
                        actual,
                        candidate_quote,
                        ExecutionAccountContext(cash, dict(available)),
                    )
                    if not allowed:
                        reasons.append(reason)
                        actual = bounded_quantity(actual, request.lot, projected)
                if request.side == "buy" and actual:
                    clipped, quote = clip_buy_to_cash(
                        model,
                        maximum=actual,
                        lot=request.lot,
                        gross_price=gross_price,
                        previous_volume=request.previous_volume,
                        available_cash=cash,
                    )
                    if clipped < actual:
                        reasons.append("cash_clipped")
                    actual = clipped
                    if 0 < actual < request.minimum_buy_shares:
                        reasons.append("minimum_buy_not_met")
                        actual = 0
                if request.side == "sell" and actual:
                    quote = quote_execution(
                        model,
                        side="sell",
                        shares=actual,
                        gross_price=gross_price,
                        previous_volume=request.previous_volume,
                    )
                    if quote.cash_value < 0:
                        reasons.append("fees_exceed_proceeds")
                        actual = 0
                if actual:
                    quote = quote_execution(
                        model,
                        side=request.side,
                        shares=actual,
                        gross_price=gross_price,
                        previous_volume=request.previous_volume,
                    )
                    if not math.isfinite(quote.cash_value):
                        raise ContractError("execution quote produced non-finite cash")
                    if request.side == "buy":
                        if quote.cash_value > cash + 1e-9:
                            raise ContractError(
                                "cash clipping left an unaffordable buy"
                            )
                        # Preserve the backtest's historical `cash += signed_value`
                        # arithmetic. Subtracting the same positive value here
                        # changes the last bit and accumulates visible 1e-9
                        # drift over hundreds of sessions despite identical fills.
                        cash += -quote.cash_value
                        available[request.instrument] = (
                            available.get(request.instrument, 0) + actual
                        )
                    else:
                        available[request.instrument] -= actual
                        cash += quote.cash_value
        if cash < -1e-9:
            raise ContractError("execution creates negative cash")
        if actual == 0:
            order_state = "rejected"
        elif actual < requested:
            order_state = "partially_filled"
        else:
            order_state = "filled"
        fills_by_index[original_index] = ExecutionFill(
            request=request,
            order_state=order_state,
            filled_quantity=actual,
            liquidity_cap_quantity=cap,
            quote=quote,
            constraint_reasons=tuple(reasons),
            cash_after=cash,
        )
    closing = {
        instrument: quantity
        for instrument, quantity in available.items()
        if quantity > 0
    }
    return [fills_by_index[index] for index in range(len(requests))], closing, cash


def quote_execution(
    model: ExecutionModel,
    *,
    side: str,
    shares: int,
    gross_price: float,
    previous_volume: float,
) -> ExecutionQuote:
    """Quote an execution without mutating caller cash or holdings."""
    model.validate()
    if side not in {"buy", "sell"} or type(shares) is not int or shares < 0:
        raise ContractError("invalid execution quote")
    if shares == 0:
        return ExecutionQuote(
            side=side,
            shares=0,
            gross_price=gross_price,
            net_price=gross_price,
            gross_notional=0.0,
            net_notional=0.0,
            commission_fee=0.0,
            transfer_fee=0.0,
            stamp_duty_fee=0.0,
            total_fee=0.0,
            impact_bps=0.0,
            slippage_cost=0.0,
            impact_cost=0.0,
            cash_value=0.0,
        )
    if (
        not math.isfinite(gross_price)
        or gross_price <= 0
        or not math.isfinite(previous_volume)
        or previous_volume <= 0
    ):
        raise ContractError(
            "filled execution requires positive price and prior-session volume"
        )
    participation = shares / previous_volume
    measure = (
        math.sqrt(participation)
        if model.impact_type == "square_root"
        else participation
    )
    impact_bps = min(
        model.impact_maximum_bps,
        model.impact_coefficient_bps * measure,
    )
    slippage_rate = model.slippage_bps / 10000
    impact_rate = impact_bps / 10000
    direction = 1 if side == "buy" else -1
    net_price = gross_price * (
        1 + (slippage_rate + impact_rate) * direction
    )
    gross_notional = shares * gross_price
    net_notional = shares * net_price
    if (
        not all(
            math.isfinite(value)
            for value in (net_price, gross_notional, net_notional)
        )
        or net_price <= 0
        or net_notional < 0
    ):
        raise ContractError("execution price/notional arithmetic is invalid")
    commission_rate = (
        model.buy_commission_bps if side == "buy" else model.sell_commission_bps
    )
    commission = half_up(
        max(
            model.minimum_commission_cny,
            net_notional * commission_rate / 10000,
        ),
        model.currency_precision,
    )
    transfer = half_up(
        net_notional * model.transfer_fee_bps / 10000,
        model.currency_precision,
    )
    stamp = (
        half_up(
            net_notional * model.stamp_duty_bps / 10000,
            model.currency_precision,
        )
        if side == "sell"
        else 0.0
    )
    total_fee = half_up(
        commission + transfer + stamp,
        model.currency_precision,
    )
    cash_value = (
        net_notional + total_fee if side == "buy" else net_notional - total_fee
    )
    return ExecutionQuote(
        side=side,
        shares=shares,
        gross_price=gross_price,
        net_price=net_price,
        gross_notional=gross_notional,
        net_notional=net_notional,
        commission_fee=commission,
        transfer_fee=transfer,
        stamp_duty_fee=stamp,
        total_fee=total_fee,
        impact_bps=impact_bps,
        slippage_cost=shares * gross_price * slippage_rate,
        impact_cost=shares * gross_price * impact_rate,
        cash_value=cash_value,
    )


def participation_capacity(
    model: ExecutionModel,
    *,
    previous_volume: float,
    lot: int,
    requested_quantity: int,
    odd_lot_liquidation: bool = False,
) -> int:
    if type(requested_quantity) is not int or requested_quantity < 0:
        raise ContractError("requested execution quantity is invalid")
    if not math.isfinite(previous_volume) or previous_volume < 0:
        raise ContractError("prior-session volume must be finite and nonnegative")
    raw_capacity = (
        previous_volume
        * model.volume_participation_cap
        * model.fill_rate_multiplier
    )
    if odd_lot_liquidation and raw_capacity + 1e-12 >= requested_quantity:
        return requested_quantity
    return floor_to_lot(raw_capacity, lot)


def clip_buy_to_cash(
    model: ExecutionModel,
    *,
    maximum: int,
    lot: int,
    gross_price: float,
    previous_volume: float,
    available_cash: float,
) -> tuple[int, ExecutionQuote]:
    if not math.isfinite(available_cash) or available_cash < 0:
        raise ContractError("available cash must be finite and nonnegative")

    def allowed(shares: int) -> bool:
        quote = quote_execution(
            model,
            side="buy",
            shares=shares,
            gross_price=gross_price,
            previous_volume=previous_volume,
        )
        return quote.cash_value <= available_cash + 1e-9

    shares = bounded_quantity(maximum, lot, allowed) if model.cash_clipping else maximum
    if not model.cash_clipping and not allowed(maximum):
        shares = 0
    quote = quote_execution(
        model,
        side="buy",
        shares=shares,
        gross_price=gross_price,
        previous_volume=previous_volume,
    )
    return shares, quote
