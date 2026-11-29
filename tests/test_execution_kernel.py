"""Shared execution arithmetic is deterministic across paper and backtests."""

from __future__ import annotations

import pandas as pd
import pytest

from uq.execution.kernel import (
    ExecutionModel,
    ExecutionRequest,
    execute_requests,
    quote_execution,
)
from uq.execution.v4_kernel import PaperExecutionKernelV4


def _backtest_config() -> dict:
    return {
        "cost_model": {
            "commission_bps": 3.0,
            "stamp_duty_bps": 5.0,
            "slippage_bps": 2.0,
            "minimum_commission_cny": 5.0,
            "impact_model": {
                "type": "square_root",
                "coefficient_bps": 40.0,
                "maximum_bps": 100.0,
            },
        },
        "execution_model": {
            "volume_participation_cap": 0.1,
            "fill_rate_multiplier": 0.5,
        },
    }


def _paper_config() -> dict:
    return {
        "contract_version": 4,
        "execution_model": {
            "volume_participation_cap": 0.1,
            "fill_rate_multiplier": 0.5,
            "slippage_bps": 2.0,
            "impact_model": {
                "type": "square_root",
                "coefficient_bps": 40.0,
                "maximum_bps": 100.0,
            },
        },
        "quantity_policy": {
            "partial_fills": True,
            "sell_before_buy": True,
            "insufficient_cash_policy": "round_down_to_lot",
        },
        "fee_policy": {
            "buy_commission_rate": 0.0003,
            "sell_commission_rate": 0.0003,
            "sell_stamp_tax_rate": 0.0005,
            "transfer_fee_rate": 0.0,
            "minimum_commission": 5.0,
            "currency_precision": 2,
        },
    }


def test_paper_and_backtest_models_quote_the_same_fill():
    backtest = ExecutionModel.from_backtest_config(_backtest_config())
    paper = ExecutionModel.from_paper_v4_config(_paper_config())
    kwargs = dict(side="buy", shares=4300, gross_price=12.34, previous_volume=100000)

    left = quote_execution(backtest, **kwargs)
    right = quote_execution(paper, **kwargs)

    assert right == left
    assert right.net_price > right.gross_price
    assert right.commission_fee == pytest.approx(
        round(right.net_notional * 0.0003, 2)
    )


def test_execution_kernel_preserves_backtest_signed_cash_addition():
    model = ExecutionModel.from_paper_v4_config(_paper_config())
    fills, _holdings, cash = execute_requests(
        model,
        [ExecutionRequest(
            instrument="A",
            side="buy",
            requested_quantity=4300,
            gross_price=12.34,
            previous_volume=100000.0,
            lot=100,
            minimum_buy_shares=100,
            sellable_quantity=0,
        )],
        holdings={},
        opening_cash=100000.0,
    )
    quote = fills[0].quote

    assert cash == 100000.0 + quote.cash_value * -1


def test_sell_before_buy_participation_partial_fill_and_cash_clipping():
    model = ExecutionModel.from_paper_v4_config(_paper_config())
    fills, holdings, cash = execute_requests(
        model,
        [
            ExecutionRequest(
                instrument="B",
                side="buy",
                requested_quantity=1000,
                gross_price=10.0,
                previous_volume=10000.0,
                lot=100,
                minimum_buy_shares=100,
                sellable_quantity=0,
            ),
            ExecutionRequest(
                instrument="A",
                side="sell",
                requested_quantity=800,
                gross_price=10.0,
                previous_volume=10000.0,
                lot=100,
                minimum_buy_shares=0,
                sellable_quantity=800,
            ),
        ],
        holdings={"A": 800},
        opening_cash=0.0,
    )

    assert fills[1].order_state == "partially_filled"
    assert fills[1].filled_quantity == 500
    assert "participation" in fills[1].constraint_reasons
    assert fills[0].order_state == "partially_filled"
    assert fills[0].filled_quantity == 400
    assert "cash_clipped" in fills[0].constraint_reasons
    assert holdings == {"A": 300, "B": 400}
    assert cash >= 0


def test_projected_nav_hook_can_resize_a_lot_aligned_buy():
    model = ExecutionModel.from_paper_v4_config(_paper_config())
    fills, holdings, _cash = execute_requests(
        model,
        [ExecutionRequest(
            instrument="A",
            side="buy",
            requested_quantity=1000,
            gross_price=10.0,
            previous_volume=100000.0,
            lot=100,
            minimum_buy_shares=100,
            sellable_quantity=0,
        )],
        holdings={},
        opening_cash=100000.0,
        projected_nav_allowed=lambda _request, shares, _quote, _account: (
            shares <= 300,
            "single_name_projected_nav",
        ),
    )

    assert fills[0].filled_quantity == 300
    assert fills[0].order_state == "partially_filled"
    assert fills[0].constraint_reasons == (
        "single_name_projected_nav",
    )
    assert holdings == {"A": 300}


def _paper_v4_config() -> dict:
    from tests.test_paper_v3_tax_contracts import _v3
    from uq.contracts.model_layer import paper_execution_identities

    config = _v3("execution_config")
    config.update({
        "contract_version": 4,
        "schema_version": "4.0.0",
        "generation_id": "0" * 64,
        "manifest_digest_sha256": "0" * 64,
        "execution_model": {
            "execution_price_basis": "execution_open_replay",
            "sell_before_buy": True,
            "cash_clipping": "round_down_to_lot",
            "volume_participation_cap": 0.1,
            "fill_rate_multiplier": 0.5,
            "slippage_bps": 2.0,
            "impact_model": {
                "type": "square_root",
                "coefficient_bps": 40.0,
                "maximum_bps": 100.0,
            },
            "projected_nav_constraints": {
                "max_single_weight": 0.5,
                "max_industry_weight": 0.8,
                "cash_reserve": 0.05,
            },
        },
    })
    config["quantity_policy"]["partial_fills"] = True
    config["price_policy"]["order_pricing_basis"] = "execution_open_replay"
    config["generation_id"], config["manifest_digest_sha256"] = (
        paper_execution_identities(config, schema_name="execution_config")
    )
    return config


def test_paper_v4_plan_and_execute_partial_fill_from_same_market_inputs():
    config = _paper_v4_config()
    instrument = "000001.XSHE"
    decision_market = {
        instrument: {"close": 10.0, "volume": 10000.0, "status": "trading"}
    }
    execution_market = {
        instrument: {
            "open": 10.0,
            "high": 10.5,
            "low": 9.5,
            "close": 10.0,
            "volume": 10000.0,
            "status": "trading",
            "limit_up": 11.0,
            "limit_down": 9.0,
        }
    }
    facts = {
        instrument: {
            "instrument": instrument,
            "suspended": False,
            "has_price_limit": True,
            "limit_up": 11.0,
            "limit_down": 9.0,
            "raw_previous_close": 10.0,
            "buy_lot": 100,
            "min_buy_shares": 100,
            "sell_lot": 100,
            "industry": "bank",
        }
    }
    kernel = PaperExecutionKernelV4()
    plan = kernel.plan(
        config,
        pd.DataFrame({
            "instrument": [instrument],
            "weight": [1.0],
        }),
        holdings=[],
        opening_cash=10000.0,
        decision_nav=10000.0,
        decision_prices={instrument: {"close": 10.0}},
        decision_market=decision_market,
        execution_market=execution_market,
        execution_facts=facts,
    )
    assert plan.iloc[0]["requested_quantity"] == 1000
    assert "participation" in plan.iloc[0]["planning_constraints"]
    result, _events, cash = kernel.execute(
        config,
        plan,
        holdings=[],
        opening_cash=10000.0,
        decision_market=decision_market,
        execution_market=execution_market,
        execution_facts=facts,
    )

    row = result.iloc[0]
    assert row["order_state"] == "partially_filled"
    assert row["requested_quantity"] == 1000
    assert row["filled_quantity"] == 400
    assert row["impact_bps"] > 0
    assert "single_name_projected_nav" in row["constraint_reasons"]
    assert cash < 10000.0


def test_paper_v4_plan_sizes_from_decision_nav_before_execution_settlement():
    config = _paper_v4_config()
    instrument = "000001.XSHE"
    market = {
        instrument: {
            "open": 10.0,
            "high": 10.5,
            "low": 9.5,
            "close": 10.0,
            "volume": 100000.0,
            "status": "trading",
            "limit_up": 11.0,
            "limit_down": 9.0,
        }
    }
    facts = {
        instrument: {
            "instrument": instrument,
            "suspended": False,
            "has_price_limit": True,
            "limit_up": 11.0,
            "limit_down": 9.0,
            "raw_previous_close": 10.0,
            "buy_lot": 100,
            "min_buy_shares": 100,
            "sell_lot": 100,
            "industry": "bank",
        }
    }

    plan = PaperExecutionKernelV4().plan(
        config,
        pd.DataFrame({"instrument": [instrument], "weight": [0.1]}),
        holdings=[],
        opening_cash=20000.0,
        decision_nav=10000.0,
        decision_prices={instrument: {"close": 10.0}},
        decision_market=market,
        execution_market=market,
        execution_facts=facts,
    )

    assert plan.iloc[0]["target_quantity"] == 100
    assert plan.iloc[0]["requested_quantity"] == 100
