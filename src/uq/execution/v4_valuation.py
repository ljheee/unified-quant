"""Close valuation for reviewed v4 paper holdings and unsettled bonus shares."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np

from ..errors import ContractError
from .corporate_action_book import PaperCorporateActionBook


@dataclass(frozen=True)
class PaperV4Valuation:
    prices: dict[str, float]
    holdings_value_cny: float
    stock_receivable_value_cny: float

    def price_rows(self) -> list[dict[str, Any]]:
        return [
            {"instrument": instrument, "price": price}
            for instrument, price in sorted(self.prices.items())
        ]


def value_paper_v4_close(
    *, day: str, holdings: Mapping[str, Mapping[str, Any]],
    book: PaperCorporateActionBook,
    market: Mapping[str, Mapping[str, Any]],
    facts: Mapping[str, Mapping[str, Any]],
    previous_prices: Mapping[str, float],
) -> PaperV4Valuation:
    """Mark held and claim shares using the v4 backtest's suspended-day rules.

    A valid raw close wins. On a suspended ex-date, use the published limit
    reference even if a prior close exists. Later suspended days carry the
    previous state price; a claim with no prior price uses its fact reference.
    Missing facts or a non-suspended name with no close refuse valuation.
    """
    ex_names = {
        event["instrument"] for event in book.schedule["ex_events"].get(day, [])
    }
    claim_events = {
        event_id: book.events[event_id]
        for event_id in book.stock_receivables
    }
    names = set(holdings) | {event["instrument"] for event in claim_events.values()}
    prices: dict[str, float] = {}
    for instrument in sorted(names):
        raw_close = (market.get(instrument) or {}).get("close")
        try:
            close = float(raw_close)
        except (TypeError, ValueError, OverflowError):
            close = float("nan")
        if math.isfinite(close) and close > 0:
            prices[instrument] = close
            continue
        fact = facts.get(instrument)
        suspended = None if fact is None else fact.get("suspended")
        if not isinstance(suspended, (bool, np.bool_)) or not bool(suspended):
            raise ContractError(
                f"v4 paper missing usable close or suspended fact for {instrument} on {day}"
            )
        prior = previous_prices.get(instrument)
        try:
            prior_price = float(prior)
        except (TypeError, ValueError, OverflowError):
            prior_price = float("nan")
        prior_valid = math.isfinite(prior_price) and prior_price > 0
        claim_on_ex_date = any(
            event["instrument"] == instrument and event["ex_date"] == day
            for event in claim_events.values()
        )
        use_reference = instrument in ex_names or (claim_on_ex_date and not prior_valid)
        if use_reference:
            candidate = fact.get("limit_reference_price")
        elif prior_valid:
            candidate = prior_price
        elif instrument not in holdings and claim_events:
            candidate = fact.get("limit_reference_price")
        else:
            raise ContractError(
                f"v4 paper has no prior close for suspended holding {instrument} on {day}"
            )
        try:
            price = float(candidate)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ContractError("v4 paper reference or prior price is invalid") from exc
        if not math.isfinite(price) or price <= 0:
            raise ContractError("v4 paper reference or prior price is invalid")
        prices[instrument] = price
    holdings_value = math.fsum(
        int(row["quantity"]) * prices[instrument]
        for instrument, row in holdings.items()
    )
    claim_value = math.fsum(
        shares * prices[claim_events[event_id]["instrument"]]
        for event_id, shares in book.stock_receivables.items()
    )
    return PaperV4Valuation(prices, holdings_value, claim_value)
