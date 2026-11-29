"""Read reviewed v4 backtest and v2 paper chains for account-level diagnostics.

The two simulations may use different fee and fill policies. Differences are
reported against explicit budgets; this does not certify live execution.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import pandas as pd

from ..backtest.corporate_actions import ACTION_EVENT_COLUMNS
from ..backtest.execution_facts import RawExecutionPriceStore
from ..contracts.gate_contracts import validate_contract
from ..contracts.model_layer import model_manifest_identities
from ..errors import ContractError
from ..execution.stores import (
    ExecutionConfigV2Store, ExecutionResultV2Store, OrderPlanV2Store,
    PaperPortfolioStateV2Store, ExecutionConfigV3Store, ExecutionResultV3Store,
    OrderPlanV3Store, PaperPortfolioStateV3Store,
    ExecutionConfigV4Store, ExecutionResultV4Store,
    OrderPlanV4Store, PaperPortfolioStateV4Store,
)
from ..execution.market_dataset_publisher import MarketDatasetPublisher
from ..portfolio.builder import TargetWeightStore
from ..research_chain.owning_contracts import BacktestMarketDatasetStore
from .metrics import session_dates
from .paper_reconciliation import _budget, compare_execution_fills
from .report import _verified_result


_ACCOUNT_FIELDS = {
    "cash": ("cash", "cash"),
    "cash_receivable_cny": ("cash_receivable", "cash_receivable_cny"),
    "stock_receivable_value_cny": ("share_receivable_value", "stock_receivable_value_cny"),
    "holdings_value_cny": ("holdings_value", "holdings_value_cny"),
    "portfolio_value_cny": ("portfolio_value", "portfolio_value_cny"),
}
_V5_ACCOUNT_FIELDS = {
    **_ACCOUNT_FIELDS,
    "dividend_tax_payable_cny": ("dividend_tax_payable", "dividend_tax_payable_cny"),
    "spendable_cash_cny": ("spendable_cash", "spendable_cash_cny"),
    "total_dividend_tax_cny": ("__cumulative_tax__", "total_dividend_tax_cny"),
    "opening_tax_debit_cny": ("__opening_tax_debit__", "opening_tax_debit_cny"),
    "sale_day_tax_accrual_cny": ("__sale_day_tax_accrual__", "sale_day_tax_accrual_cny"),
}


def _account_budget(values: dict, *, fields: dict = _ACCOUNT_FIELDS) -> dict[str, float]:
    expected = {f"maximum_{name}_gap" for name in fields}
    if not isinstance(values, dict) or set(values) != expected:
        raise ContractError(
            "v4 paper reconciliation requires five account budgets"
            if len(fields) == 5 else "v5 paper reconciliation requires ten account budgets"
        )
    output = {}
    for name, value in values.items():
        try:
            numeric = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ContractError(f"invalid v4 paper reconciliation budget: {name}") from exc
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(numeric) or numeric < 0):
            raise ContractError(f"invalid v4 paper reconciliation budget: {name}")
        output[name] = numeric
    return output


def _event_rows(frame: pd.DataFrame, *, start: str, end: str) -> tuple[list[dict], list[dict]]:
    if frame.columns.tolist() != ACTION_EVENT_COLUMNS:
        raise ContractError("v4 paper reconciliation action panel has invalid columns")
    dividend = frame.loc[frame["event_type"] == "dividend"]
    relevant = dividend.loc[dividend["ex_date"].between(start, end)]
    if relevant["record_date"].lt(start).any():
        raise ContractError("v4 paper window starts after a relevant dividend record date")
    columns = [name for name in ACTION_EVENT_COLUMNS if name not in {
        "window_start", "window_end", "coverage_complete",
    }]
    rows = relevant[columns].astype(object).where(pd.notna(relevant[columns]), None)
    events = sorted(rows.to_dict("records"), key=lambda row: row["event_id"])
    review_rows = frame.loc[frame["event_type"].isin({
        "dividend_coverage", "rights_issue_coverage", "rights_issue_exclusion",
        "special_action_coverage", "special_action_exclusion",
        "dividend_resolution_coverage",
        "pure_share_cash_coverage",
    })]
    reviewed = review_rows[ACTION_EVENT_COLUMNS].astype(object).where(
        pd.notna(review_rows[ACTION_EVENT_COLUMNS]), None,
    )
    return events, sorted(reviewed.to_dict("records"), key=lambda row: row["event_id"])


def _same_action_inputs(
    backtest_root: Path, paper_action_root: Path, backtest_binding: dict,
    paper_binding: dict, *, start: str, end: str,
) -> None:
    backtest = BacktestMarketDatasetStore(backtest_root).read_frame(
        backtest_binding["dataset_generation_id"], backtest_binding["data_checksum_sha256"],
        dataset_type="corporate_action_events", required_columns=set(ACTION_EVENT_COLUMNS),
    )
    paper = BacktestMarketDatasetStore(paper_action_root).read_frame(
        paper_binding["dataset_generation_id"], paper_binding["data_checksum_sha256"],
        dataset_type="corporate_action_events", required_columns=set(ACTION_EVENT_COLUMNS),
    )
    if _event_rows(backtest, start=start, end=end) != _event_rows(paper, start=start, end=end):
        raise ContractError("v4 paper and backtest corporate-action inputs differ")


def _same_price_inputs(
    backtest_root: Path, paper_market_root: Path, config: dict, sessions: list[str],
) -> None:
    """Require the paper bars to be published from the backtest's raw partitions."""
    publisher = MarketDatasetPublisher(paper_market_root)
    paper_binding = publisher.build_set_binding(
        "bars_daily_v2",
        window_start=pd.Timestamp(sessions[0]).date(),
        window_end=pd.Timestamp(sessions[-1]).date(),
    )
    if config["price_source_binding"] == paper_binding:
        return
    RawExecutionPriceStore(backtest_root).read_window(
        sessions[0], sessions[-1], config["price_source_binding"],
    )
    paper_sessions = [
        day.isoformat()
        for day in publisher.list_partition_dates("bars_daily_v2")
        if pd.Timestamp(sessions[0]).date() <= day <= pd.Timestamp(sessions[-1]).date()
    ]
    if paper_sessions != sessions:
        raise ContractError("v5 paper and backtest price sessions differ")
    canonical_root = backtest_root / "canonical" / "bars_daily" / "v2"
    for session in sessions:
        paper = publisher.read_partition_frame("bars_daily_v2", pd.Timestamp(session).date())[0]
        path = canonical_root / f"date={session}" / "manifest.json"
        try:
            canonical = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ContractError("v5 backtest canonical price manifest is unavailable") from exc
        validate_contract("canonical_manifest.v2.json", canonical)
        if (
            paper["source_generation_id"] != canonical["generation_id"]
            or paper["source_data_checksum_sha256"] != canonical["data_checksum_sha256"]
            or paper["data_checksum_sha256"] != canonical["data_checksum_sha256"]
        ):
            raise ContractError("v5 paper and backtest price sources differ")


def _compare_published_paper_backtest_window(
    *, backtest_root: Path, backtest_generation: str,
    paper_root: Path, paper_pairs: list[dict[str, str]],
    paper_action_root: Path, paper_market_root: Path,
    fill_budget: dict, account_budget: dict,
    target_root: Path | None = None,
    backtest_version: int = 4, tax_review_path: Path | None = None,
    paper_version: int = 2,
) -> dict:
    """Compare one continuous paper result/state pair per backtest decision.

    Every input is read through its owning store. A comparable report requires
    the same target intent, calendar successor, action semantics and relevant
    dividend/rights facts. The differences remain simulation diagnostics.
    """
    backtest_root, paper_root = Path(backtest_root), Path(paper_root)
    action_root, market_root = Path(paper_action_root), Path(paper_market_root)
    target_root = Path(target_root or backtest_root)
    account_fields = _V5_ACCOUNT_FIELDS if backtest_version == 5 else _ACCOUNT_FIELDS
    fills_policy = _budget(fill_budget)
    account_policy = _account_budget(account_budget, fields=account_fields)
    backtest, config, artifacts = _verified_result(backtest_root, backtest_generation)
    if backtest["contract_version"] != backtest_version:
        raise ContractError(
            f"paper reconciliation requires a v{backtest_version} backtest"
        )
    calendar_binding = config["calendar_binding"]
    calendar = BacktestMarketDatasetStore(backtest_root).read_frame(
        calendar_binding["generation_id"], calendar_binding["checksum_sha256"],
        dataset_type="calendar", required_columns={"date"},
    )
    sessions = session_dates(calendar["date"].tolist(), label="v4 backtest calendar")
    if sessions != sorted(set(sessions)):
        raise ContractError("v4 backtest calendar is not ordered and unique")
    targets = backtest["target_weight_bindings"]
    expected = [item["decision_date"] for item in targets]
    if (not expected or expected != sorted(set(expected))
            or not isinstance(paper_pairs, list) or len(paper_pairs) != len(expected)):
        raise ContractError("v4 paper results must cover every backtest decision once")
    if any(not isinstance(pair, dict) or set(pair) != {
        "execution_result_generation_id", "paper_portfolio_state_generation_id",
    } or any(not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
             for value in pair.values()) for pair in paper_pairs):
        raise ContractError("v4 paper result/state pairs are malformed")
    expected_pairs = set()
    for decision in expected:
        if decision not in sessions or sessions.index(decision) + 1 >= len(sessions):
            raise ContractError("v4 backtest decision has no following execution session")
        expected_pairs.add((sessions[sessions.index(decision) + 1], decision))
    if paper_version == 4:
        if backtest_version != 5 or tax_review_path is None:
            raise ContractError(
                "paper execution v4 reconciliation requires v5 backtest and issuer tax review"
            )
        common = dict(
            action_root=action_root,
            market_root=market_root,
            tax_review_path=Path(tax_review_path),
        )
        results = ExecutionResultV4Store(paper_root, **common)
        plans = OrderPlanV4Store(paper_root, **common)
        configs = ExecutionConfigV4Store(paper_root, **common)
        states = PaperPortfolioStateV4Store(paper_root, **common)
    elif backtest_version == 5:
        if tax_review_path is None:
            raise ContractError("v5 paper reconciliation requires issuer tax review")
        common = dict(
            action_root=action_root, market_root=market_root,
            tax_review_path=Path(tax_review_path),
        )
        results = ExecutionResultV3Store(paper_root, **common)
        plans = OrderPlanV3Store(paper_root, **common)
        configs = ExecutionConfigV3Store(paper_root, **common)
        states = PaperPortfolioStateV3Store(paper_root, **common)
    else:
        common = dict(action_root=action_root, market_root=market_root)
        results = ExecutionResultV2Store(paper_root, **common)
        plans = OrderPlanV2Store(paper_root, **common)
        configs = ExecutionConfigV2Store(paper_root, **common)
        states = PaperPortfolioStateV2Store(paper_root, **common)
    # Ancestor verification is recursive and intentionally replays continuous
    # state. Reading an arbitrary hash-ordered account from the year's midpoint
    # therefore exhausts the interpreter stack even though every individual
    # binding is valid. Normalize the caller's pairs to decision-date order so
    # the bounded read cache can reuse each predecessor once.
    paper_pairs = sorted(
        paper_pairs,
        key=lambda pair: results._read_manifest(
            pair["execution_result_generation_id"]
        )[1]["decision_date"],
    )
    equity = artifacts["equity_curve"].copy()
    equity_dates = session_dates(equity["date"].tolist(), label="v4 backtest equity")
    if equity_dates != sessions:
        raise ContractError("v4 backtest equity does not cover its governed calendar")
    equity.index = equity_dates
    cumulative_tax: dict[str, float] = {}
    tax_flows: dict[str, dict[str, float]] = {}
    if backtest_version == 5:
        ledger = artifacts["dividend_tax_ledger"]
        if list(ledger.columns) != [
            "date", "instrument", "event", "tax_cny", "cash_delta_cny",
            "payable_after_cny",
        ]:
            raise ContractError("v5 backtest tax ledger has invalid columns")
        accrued = ledger.loc[ledger["event"].eq("sale_day_tax_accrual")]
        accrued_by_day = accrued.groupby("date")["tax_cny"].sum().to_dict()
        debit = ledger.loc[ledger["event"].eq("prior_session_tax_debit")]
        debit_by_day = debit.groupby("date")["cash_delta_cny"].sum().to_dict()
        running = 0.
        for day in sessions:
            running = round(running + float(accrued_by_day.get(day, 0.)), 2)
            cumulative_tax[day] = running
            tax_flows[day] = {
                "opening_tax_debit_cny": -float(debit_by_day.get(day, 0.)),
                "sale_day_tax_accrual_cny": float(accrued_by_day.get(day, 0.)),
            }
        if abs(running - float(backtest["summary_metrics"]["total_dividend_tax_cny"])) > 1e-6:
            raise ContractError("v5 backtest cumulative tax differs from summary")
    fills = artifacts["fills"].reset_index(drop=True)
    fill_pairs = set(zip(
        session_dates(fills["date"].tolist(), label="v4 backtest fill date"),
        session_dates(fills["decision_date"].tolist(), label="v4 backtest fill decision"),
    ))
    if fill_pairs - expected_pairs:
        raise ContractError("v4 backtest fills contain a decision outside the target window")
    daily = []
    seen_dates: set[str] = set()
    seen_results: set[str] = set()
    seen_states: set[str] = set()
    first_config = None
    first_action = None
    for pair in paper_pairs:
        result_id = pair["execution_result_generation_id"]
        state_id = pair["paper_portfolio_state_generation_id"]
        if (result_id in seen_results or state_id in seen_states):
            raise ContractError("v4 paper result/state generation is duplicated")
        seen_results.add(result_id)
        seen_states.add(state_id)
        result, paper_fills = results.read(result_id)
        state, _ = states.read(state_id)
        plan, _ = plans.read(result["order_plan_generation_id"])
        paper_config = configs.read(plan["execution_config_generation_id"])
        decision, execution = result["decision_date"], result["execution_date"]
        if decision in seen_dates or decision not in expected:
            raise ContractError("v4 paper decision date is duplicated or outside backtest targets")
        seen_dates.add(decision)
        target = targets[expected.index(decision)]
        expected_binding = {
            "family": "target_weights_v1", "generation_id": target["generation_id"],
            "manifest_digest_sha256": target["manifest_digest_sha256"],
        }
        if result["target_weights_binding"] != expected_binding:
            raise ContractError("v4 paper and backtest target weights differ")
        published_target, _ = TargetWeightStore(target_root).read(target["generation_id"], decision)
        if model_manifest_identities(published_target, schema_name="target_weights") != (
            target["generation_id"], target["manifest_digest_sha256"],
        ):
            raise ContractError("v4 paper target-weight identity mismatch")
        if (decision not in sessions or sessions.index(decision) + 1 >= len(sessions)
                or sessions[sessions.index(decision) + 1] != execution):
            raise ContractError("v4 paper execution is not the next backtest session")
        if (state["state_date"] != execution
                or state["execution_result_binding"]["generation_id"] != result_id
                or state["execution_result_binding"]["manifest_digest_sha256"]
                != result["manifest_digest_sha256"]):
            raise ContractError("v4 paper state does not bind its execution result")
        paper_model = dict(paper_config["corporate_action_model"])
        if backtest_version == 5:
            if paper_model.pop("cash_amount_basis", None) != "issuer_reviewed_gross":
                raise ContractError("v5 paper cash basis is not issuer-reviewed gross")
        if paper_model != config["corporate_action_model"]:
            raise ContractError("v4 paper and backtest corporate-action models differ")
        if backtest_version == 5:
            if (paper_config["dividend_tax_review_binding"]
                    != config["dividend_tax_review_binding"]
                    or paper_config["dividend_tax_account_model"]
                    != config["dividend_tax_account_model"]
                    or paper_config["execution_facts_binding"]
                    != config["execution_facts_binding"]):
                raise ContractError("v5 paper and backtest tax review or facts differ")
        if paper_version == 4:
            paper_execution = paper_config["execution_model"]
            backtest_execution = config["execution_model"]
            backtest_cost = config["cost_model"]
            paper_fee = paper_config["fee_policy"]
            if (
                paper_execution["volume_participation_cap"]
                != backtest_execution["volume_participation_cap"]
                or paper_execution["fill_rate_multiplier"]
                != backtest_execution["fill_rate_multiplier"]
                or paper_execution["slippage_bps"]
                != backtest_cost["slippage_bps"]
                or paper_execution["impact_model"] != backtest_cost["impact_model"]
                or paper_fee["buy_commission_rate"] * 10000
                != backtest_cost["commission_bps"]
                or paper_fee["sell_commission_rate"] * 10000
                != backtest_cost["commission_bps"]
                or paper_fee["sell_stamp_tax_rate"] * 10000
                != backtest_cost["stamp_duty_bps"]
                or paper_fee["transfer_fee_rate"] != 0
                or paper_fee["minimum_commission"]
                != backtest_cost["minimum_commission_cny"]
            ):
                raise ContractError(
                    "paper execution v4 cost, liquidity or impact semantics differ from backtest"
                )
        if decision == expected[0]:
            first_config = paper_config
        if first_action is None:
            first_action = result["corporate_action_binding"]
        elif result["corporate_action_binding"] != first_action:
            raise ContractError("v4 paper action panel changes inside the comparison window")
        comparison_fills = paper_fills
        if paper_version == 4:
            comparison_fills = paper_fills.rename(columns={
                "net_price": "price",
                "total_fee": "fee_amount",
            }).copy()
        day_fills = compare_execution_fills(
            fills, comparison_fills, decision_date=decision, execution_date=execution,
            budget=fills_policy,
        )
        account = {}
        for name, (back_field, paper_field) in account_fields.items():
            try:
                if back_field == "__cumulative_tax__":
                    back_value = cumulative_tax[execution]
                elif back_field in {"__opening_tax_debit__", "__sale_day_tax_accrual__"}:
                    back_value = tax_flows[execution][name]
                else:
                    back_value = float(equity.loc[execution, back_field])
                paper_value = float(
                    result[paper_field] if back_field in {
                        "__opening_tax_debit__", "__sale_day_tax_accrual__",
                    } else state[paper_field]
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ContractError(f"v4 paper account field {name} is missing or invalid") from exc
            if not math.isfinite(back_value) or not math.isfinite(paper_value):
                raise ContractError(f"v4 paper account field {name} is not finite")
            account[name] = {
                "backtest": back_value, "paper": paper_value,
                "absolute_gap": abs(back_value - paper_value),
            }
        daily.append({
            "decision_date": decision, "execution_date": execution,
            "fill": day_fills, "account": account,
            "paper_state_mode": state["state_mode"],
            "source_bindings": {
                "execution_result": {"generation_id": result_id,
                                     "manifest_digest_sha256": result["manifest_digest_sha256"]},
                "paper_portfolio_state": {"generation_id": state_id,
                                          "manifest_digest_sha256": state["manifest_digest_sha256"]},
                "previous_paper_state": state["previous_state_binding"],
                "order_plan": {"generation_id": plan["generation_id"],
                               "manifest_digest_sha256": plan["manifest_digest_sha256"]},
                "execution_config": {"generation_id": paper_config["generation_id"],
                                     "manifest_digest_sha256": paper_config["manifest_digest_sha256"]},
                "target_weights": target,
            },
        })
    daily.sort(key=lambda item: item["decision_date"])
    if [item["decision_date"] for item in daily] != expected:
        raise ContractError("v4 paper results do not cover every backtest decision exactly once")
    if (daily[0]["paper_state_mode"] != "initial"
            or daily[0]["source_bindings"]["previous_paper_state"] is not None):
        raise ContractError("v4 paper comparison must begin with an initial state")
    for previous, current in zip(daily, daily[1:]):
        prior = previous["source_bindings"]["paper_portfolio_state"]
        if (current["paper_state_mode"] != "continuation"
                or current["source_bindings"]["previous_paper_state"] != {
                    "family": f"paper_portfolio_state_v{paper_version}",
                    "generation_id": prior["generation_id"],
                    "manifest_digest_sha256": prior["manifest_digest_sha256"],
                }):
            raise ContractError("v4 paper states are not one continuous account")
    assert first_config is not None and first_action is not None
    initial = first_config["initial_state"]
    first_equity = equity.loc[expected[0]]
    if (first_config["state_mode"] != "initial" or initial["holdings"]
            or abs(float(initial["cash"]) - float(first_equity["cash"])) > 1e-6
            or abs(float(first_equity["holdings_value"])) > 1e-6
            or abs(float(first_equity["cash_receivable"])) > 1e-6
            or abs(float(first_equity["share_receivable_value"])) > 1e-6):
        raise ContractError("v4 paper and backtest opening accounts are not comparable")
    if backtest_version == 5:
        first_equity_tax = float(first_equity["dividend_tax_payable"])
        if first_equity_tax != 0.:
            raise ContractError("v5 paper comparison must start without tax payable")
        _same_price_inputs(backtest_root, market_root, config, sessions)
    _same_action_inputs(
        backtest_root, action_root, config["corporate_action_binding"], first_action,
        start=expected[0], end=daily[-1]["execution_date"],
    )
    fill_metrics = {
        "orders_compared": sum(item["fill"]["metrics"]["orders_compared"] for item in daily),
        "unmatched_orders": sum(item["fill"]["metrics"]["unmatched_orders"] for item in daily),
        "requested_quantity_gap": sum(item["fill"]["metrics"]["requested_quantity_gap"] for item in daily),
        "filled_quantity_gap": sum(item["fill"]["metrics"]["filled_quantity_gap"] for item in daily),
        "maximum_execution_price_gap_bps": max(
            item["fill"]["metrics"]["maximum_execution_price_gap_bps"] for item in daily),
        "fee_gap_cny": sum(item["fill"]["metrics"]["fee_gap_cny"] for item in daily),
    }
    account_metrics = {
        name: max(item["account"][name]["absolute_gap"] for item in daily)
        for name in account_fields
    }
    within = (
        fill_metrics["unmatched_orders"] <= fills_policy["maximum_unmatched_orders"]
        and fill_metrics["requested_quantity_gap"] <= fills_policy["maximum_requested_quantity_gap"]
        and fill_metrics["filled_quantity_gap"] <= fills_policy["maximum_filled_quantity_gap"]
        and fill_metrics["maximum_execution_price_gap_bps"]
        <= fills_policy["maximum_execution_price_gap_bps"]
        and fill_metrics["fee_gap_cny"] <= fills_policy["maximum_fee_gap_cny"]
        and all(account_metrics[name] <= account_policy[f"maximum_{name}_gap"]
                for name in account_fields)
    )
    return {
        "profile": f"paper_backtest_v{backtest_version}_account_difference_v1",
        "scope": "deterministic_simulation_difference_only",
        "backtest": {"generation_id": backtest_generation,
                     "manifest_digest_sha256": backtest["manifest_digest_sha256"]},
        "period_start": expected[0], "period_end": daily[-1]["execution_date"],
        "expected_decision_dates": expected, "coverage_complete": True,
        "fill_budget": fills_policy, "account_budget": account_policy,
        "fill_metrics": fill_metrics, "account_maximum_gaps": account_metrics,
        "budget_status": "within_declared_budget" if within else "exceeds_declared_budget",
        "daily": daily,
    }


def compare_published_v4_paper_backtest_window(
    *, backtest_root: Path, backtest_generation: str,
    paper_root: Path, paper_pairs: list[dict[str, str]],
    paper_action_root: Path, paper_market_root: Path,
    fill_budget: dict, account_budget: dict,
    target_root: Path | None = None,
) -> dict:
    """Compare a reviewed v4 backtest with its continuous v2 paper account."""
    return _compare_published_paper_backtest_window(
        backtest_root=backtest_root, backtest_generation=backtest_generation,
        paper_root=paper_root, paper_pairs=paper_pairs,
        paper_action_root=paper_action_root, paper_market_root=paper_market_root,
        fill_budget=fill_budget, account_budget=account_budget,
        target_root=target_root,
    )


def compare_published_v5_paper_backtest_window(
    *, backtest_root: Path, backtest_generation: str,
    paper_root: Path, paper_pairs: list[dict[str, str]],
    paper_action_root: Path, paper_market_root: Path,
    tax_review_path: Path,
    fill_budget: dict, account_budget: dict,
    target_root: Path | None = None,
) -> dict:
    """Compare v5 and v3 accounts with the same reviewed tax and fact inputs."""
    return _compare_published_paper_backtest_window(
        backtest_root=backtest_root, backtest_generation=backtest_generation,
        paper_root=paper_root, paper_pairs=paper_pairs,
        paper_action_root=paper_action_root, paper_market_root=paper_market_root,
        fill_budget=fill_budget, account_budget=account_budget,
        target_root=target_root, backtest_version=5,
        tax_review_path=tax_review_path, paper_version=3,
    )


def compare_published_v5_paper_execution_v4_window(
    *, backtest_root: Path, backtest_generation: str,
    paper_root: Path, paper_pairs: list[dict[str, str]],
    paper_action_root: Path, paper_market_root: Path,
    tax_review_path: Path,
    fill_budget: dict, account_budget: dict,
    target_root: Path | None = None,
) -> dict:
    """Compare a v5 backtest with the continuous shared-kernel v4 paper chain."""
    return _compare_published_paper_backtest_window(
        backtest_root=backtest_root,
        backtest_generation=backtest_generation,
        paper_root=paper_root,
        paper_pairs=paper_pairs,
        paper_action_root=paper_action_root,
        paper_market_root=paper_market_root,
        fill_budget=fill_budget,
        account_budget=account_budget,
        target_root=target_root,
        backtest_version=5,
        tax_review_path=tax_review_path,
        paper_version=4,
    )
