"""Build one reviewed action and tax session for separate v2/v3 paper chains."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

import pandas as pd

from ..contracts.model_layer import ModelContractLoader, paper_execution_identities, sha256_json
from ..errors import ContractError
from .corporate_action_book import PaperCorporateActionBook
from .engine import PaperExecutionEngine
from .planner import PaperOrderPlanner
from .paper_tax_book import PaperDomesticIndividualTaxBook
from .state import PaperPortfolioStateBuilder
from .v4_kernel import PaperExecutionKernelV4
from .v4_valuation import PaperV4Valuation, value_paper_v4_close

_ZERO_HASH = "0" * 64


def _bar_binding(config: Mapping[str, Any], field: str) -> dict[str, str]:
    source = config[field]
    return {
        "family": source["dataset_family"],
        "generation_id": source["generation_id"],
        "manifest_digest_sha256": source["manifest_digest_sha256"],
    }


@dataclass
class PaperV4SessionDraft:
    """Result ready for publication, plus state data awaiting that result's ID."""

    config: dict[str, Any]
    result_frame: pd.DataFrame
    result_manifest: dict[str, Any]
    state_frame: pd.DataFrame
    action_snapshot: dict[str, Any]
    action_ledger: list[dict[str, Any]]
    valuation: PaperV4Valuation
    closing_cash: float
    tax_snapshot: dict[str, Any] | None = None
    tax_ledger: list[dict[str, Any]] | None = None
    tax_payable_cny: float = 0.
    total_dividend_tax_cny: float = 0.

    def state_manifest(self, published_result: Mapping[str, Any]) -> dict[str, Any]:
        if (published_result["execution_id"] != self.config["execution_id"]
                or published_result["execution_date"] != self.config["execution_date"]
                or not math.isclose(float(published_result["closing_cash"]), self.closing_cash,
                                    rel_tol=0.0, abs_tol=1e-6)):
            raise ContractError("v4 paper state draft requires its published result")
        previous = self.config["input_state_binding"]
        cash_claim = math.fsum(self.action_snapshot["cash_receivables"].values())
        stock_claim_shares = sum(self.action_snapshot["stock_receivables"].values())
        holdings_value = self.valuation.holdings_value_cny
        stock_claim_value = self.valuation.stock_receivable_value_cny
        nav = (self.closing_cash + cash_claim + stock_claim_value + holdings_value
               - self.tax_payable_cny)
        if not math.isclose(float(published_result["closing_portfolio_value"]), nav,
                            rel_tol=0.0, abs_tol=1e-6):
            raise ContractError("v4 paper state draft NAV differs from published result")
        manifest = {
            "contract_version": self.config["contract_version"],
            "schema_version": (
                "4.0.0"
                if self.config["contract_version"] == 4 else "1.0.0"
            ),
            "execution_id": self.config["execution_id"],
            "state_date": self.config["execution_date"],
            "state_mode": self.config["state_mode"],
            "cash": self.closing_cash,
            "data_file": "data.parquet",
            "data_checksum_sha256": _ZERO_HASH,
            "columns": PaperPortfolioStateBuilder.COLUMNS,
            "dtypes": PaperPortfolioStateBuilder.DTYPES,
            "row_count": int(len(self.state_frame)),
            "key_uniqueness": "instrument",
            "logical_fingerprint": sha256_json(self.state_frame.to_dict(orient="records")),
            "serialization_profile_id": "parquet-v1",
            "target_weights_binding": dict(self.config["target_weights_binding"]),
            "previous_state_binding": None if previous is None else {
                key: previous[key]
                for key in ("family", "generation_id", "manifest_digest_sha256")
            },
            "execution_result_binding": {
                "family": f"execution_result_v{self.config['contract_version']}",
                "generation_id": published_result["generation_id"],
                "manifest_digest_sha256": published_result["manifest_digest_sha256"],
            },
            "risk_decision_binding": dict(self.config["risk_decision_binding"]),
            "market_data_binding": _bar_binding(self.config, "market_data_binding"),
            "execution_market_binding": _bar_binding(self.config, "execution_market_binding"),
            "corporate_action_binding": dict(self.config["corporate_action_binding"]),
            "action_calendar_binding": dict(self.config["action_calendar_binding"]),
            "execution_facts_binding": dict(self.config["execution_facts_binding"]),
            "corporate_action_model": dict(self.config["corporate_action_model"]),
            "action_book_snapshot": self.action_snapshot,
            "corporate_action_ledger": self.action_ledger,
            "cash_receivable_cny": cash_claim,
            "stock_receivable_shares": stock_claim_shares,
            "stock_receivable_value_cny": stock_claim_value,
            "valuation_prices": self.valuation.price_rows(),
            "holdings_value_cny": holdings_value,
            "portfolio_value_cny": nav,
            "run_id": self.config["run_id"],
            "created_at": self.config["created_at"],
            "quality_report_checksum_sha256": _ZERO_HASH,
            "manifest_digest_sha256": _ZERO_HASH,
            "generation_id": _ZERO_HASH,
        }
        if self.config["contract_version"] == 4:
            manifest["execution_model"] = dict(self.config["execution_model"])
        if self.config["contract_version"] in {3, 4}:
            if self.tax_snapshot is None or self.tax_ledger is None:
                raise ContractError("v3 paper state draft requires closed tax evidence")
            manifest.update({
                "dividend_tax_review_binding": dict(self.config["dividend_tax_review_binding"]),
                "dividend_tax_account_model": dict(self.config["dividend_tax_account_model"]),
                "dividend_tax_book_snapshot": self.tax_snapshot,
                "dividend_tax_ledger": self.tax_ledger,
                "dividend_tax_payable_cny": self.tax_payable_cny,
                "total_dividend_tax_cny": self.total_dividend_tax_cny,
                "spendable_cash_cny": self.closing_cash - self.tax_payable_cny,
            })
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name="paper_portfolio_state"
        )
        ModelContractLoader.validate("paper_portfolio_state", manifest)
        return manifest


@dataclass(frozen=True)
class PaperV4Opening:
    """Verified decision close and settled execution-day opening."""

    input_holdings: list[dict[str, Any]]
    opening_cash: float
    opening_nav: float
    previous_prices: dict[str, float]
    settled_holdings: list[dict[str, Any]]
    settled_cash: float
    settlement_ledger: list[dict[str, Any]]
    tax_book: PaperDomesticIndividualTaxBook | None = None
    tax_ledger: list[dict[str, Any]] | None = None
    tax_debited_cny: float = 0.


def prepare_v4_paper_opening(
    config: Mapping[str, Any], action_book: PaperCorporateActionBook, *,
    previous_state_manifest: Mapping[str, Any] | None = None,
    previous_state_frame: pd.DataFrame | None = None,
    decision_prices: Mapping[str, Mapping[str, Any]] | None = None,
) -> PaperV4Opening:
    """Advance a fresh bound book from the decision close to execution open.

    Planning and fill construction call this on separate book instances. It
    consumes the supplied instance so neither path can accidentally settle a
    dividend twice.
    """
    engine = PaperExecutionEngine()
    engine._validate_config(config)
    action = config["corporate_action_binding"]
    if (config["contract_version"] not in {2, 3, 4}
            or action_book.panel_generation_id != action["dataset_generation_id"]
            or action_book.panel_checksum_sha256 != action["data_checksum_sha256"]):
        raise ContractError("paper opening requires its bound action panel")
    tax_book = (PaperDomesticIndividualTaxBook(action_book)
                if config["contract_version"] in {3, 4} else None)
    dates = action_book.trading_dates
    if (config["decision_date"] not in dates or config["execution_date"] not in dates
            or dates.index(config["execution_date"])
            != dates.index(config["decision_date"]) + 1):
        raise ContractError("v4 paper execution must follow the decision session")
    if config["state_mode"] == "initial":
        if previous_state_manifest is not None or previous_state_frame is not None:
            raise ContractError("initial v4 paper session cannot have a prior state")
        input_holdings = [dict(row) for row in config["initial_state"]["holdings"]]
        prior_cash = float(config["initial_state"]["cash"])
        previous_prices: dict[str, float] = {}
        if config["decision_date"] != dates[0]:
            raise ContractError("initial v4 paper decision must start the action calendar")
        action_book.open_session(config["decision_date"])
        if tax_book is not None:
            tax_book.open_session(
                config["decision_date"], prior_holdings={}, cash_cny=prior_cash,
            )
        action_book.close_session(
            config["decision_date"],
            {str(row["instrument"]): int(row["quantity"]) for row in input_holdings},
        )
        if tax_book is not None:
            tax_book.close_session(config["decision_date"], closing_holdings={})
        if decision_prices is None:
            raise ContractError("initial v4 paper opening requires decision prices")
        opening_nav = engine._portfolio_value(
            prior_cash, engine._holdings_by_instrument(input_holdings),
            decision_prices, "decision", require_positive_price=True,
        )
    else:
        if previous_state_manifest is None or previous_state_frame is None:
            raise ContractError("continuation v4 paper session requires a prior state")
        binding = config["input_state_binding"]
        if (previous_state_manifest["generation_id"] != binding["generation_id"]
                or previous_state_manifest["manifest_digest_sha256"]
                != binding["manifest_digest_sha256"]
                or previous_state_manifest["state_date"] != config["decision_date"]
                or action_book.snapshot() != previous_state_manifest["action_book_snapshot"]):
            raise ContractError("v4 paper prior state does not match the config binding")
        if tax_book is not None:
            tax_book = PaperDomesticIndividualTaxBook(
                action_book, snapshot=previous_state_manifest["dividend_tax_book_snapshot"],
            )
        input_holdings = previous_state_frame.to_dict(orient="records")
        prior_cash = float(previous_state_manifest["cash"])
        opening_nav = float(previous_state_manifest["portfolio_value_cny"])
        previous_prices = {
            item["instrument"]: float(item["price"])
            for item in previous_state_manifest["valuation_prices"]
        }
    opened = action_book.open_portfolio_session(
        config["execution_date"], input_holdings, prior_cash,
    )
    tax_open = None
    if tax_book is not None:
        tax_open = tax_book.open_session(
            config["execution_date"],
            prior_holdings={str(row["instrument"]): int(row["quantity"])
                            for row in input_holdings},
            cash_cny=float(opened["available_cash_cny"]),
        )
    return PaperV4Opening(
        input_holdings=input_holdings, opening_cash=prior_cash,
        opening_nav=opening_nav, previous_prices=previous_prices,
        settled_holdings=[dict(row) for row in opened["holdings"]],
        settled_cash=(float(tax_open["cash_after_tax_debit_cny"])
                      if tax_open is not None else float(opened["available_cash_cny"])),
        settlement_ledger=[dict(row) for row in opened["effects"]["ledger"]],
        tax_book=tax_book,
        tax_ledger=(list(tax_open["ledger"]) if tax_open is not None else None),
        tax_debited_cny=(float(tax_open["tax_debited_cny"])
                         if tax_open is not None else 0.),
    )


def _kernel_plan_manifest(
    config: Mapping[str, Any],
    frame: pd.DataFrame,
) -> dict[str, Any]:
    return {
        "contract_version": 4,
        "schema_version": "4.0.0",
        "execution_id": config["execution_id"],
        "state_mode": config["state_mode"],
        "execution_config_generation_id": config["generation_id"],
        "decision_date": config["decision_date"],
        "execution_date": config["execution_date"],
        "data_file": "data.parquet",
        "data_checksum_sha256": _ZERO_HASH,
        "columns": PaperExecutionKernelV4.PLAN_COLUMNS,
        "dtypes": PaperExecutionKernelV4.PLAN_DTYPES,
        "row_count": int(len(frame)),
        "key_uniqueness": ["plan_sequence"],
        "logical_fingerprint": sha256_json(
            frame.sort_values("plan_sequence", kind="mergesort").to_dict(
                orient="records"
            )
        ),
        "serialization_profile_id": "parquet-v1",
        "target_weights_binding": dict(config["target_weights_binding"]),
        "input_state_binding": config["input_state_binding"],
        "initial_state_provenance_sha256": (
            config["initial_state"]["provenance_sha256"]
            if config["state_mode"] == "initial" else None
        ),
        "market_data_binding": _bar_binding(config, "market_data_binding"),
        "execution_market_binding": _bar_binding(config, "execution_market_binding"),
        "calendar_binding": dict(config["calendar_binding"]),
        "suspension_binding": dict(config["suspension_binding"]),
        "corporate_action_binding": dict(config["corporate_action_binding"]),
        "action_calendar_binding": dict(config["action_calendar_binding"]),
        "execution_facts_binding": dict(config["execution_facts_binding"]),
        "corporate_action_model": dict(config["corporate_action_model"]),
        "execution_model": dict(config["execution_model"]),
        "risk_decision_binding": dict(config["risk_decision_binding"]),
        "ordered_cash_residual_sequence": [
            int(row["plan_sequence"])
            for row in frame.to_dict("records")
            if row["side"] == "buy"
        ],
        "run_id": config["run_id"],
        "created_at": config["created_at"],
        "quality_report_checksum_sha256": _ZERO_HASH,
        "manifest_digest_sha256": _ZERO_HASH,
        "generation_id": _ZERO_HASH,
    }


def _build_kernel_paper_session(
    config: Mapping[str, Any],
    plan_manifest: Mapping[str, Any],
    plan_frame: pd.DataFrame,
    target_weights: pd.DataFrame,
    action_book: PaperCorporateActionBook,
    decision_prices: Mapping[str, Mapping[str, Any]],
    decision_market: Mapping[str, Mapping[str, Any]],
    execution_market: Mapping[str, Mapping[str, Any]],
    execution_facts: Mapping[str, Mapping[str, Any]],
    *,
    suspended: set[str],
    previous_state_manifest: Mapping[str, Any] | None,
    previous_state_frame: pd.DataFrame | None,
) -> PaperV4SessionDraft:
    opening = prepare_v4_paper_opening(
        config,
        action_book,
        previous_state_manifest=previous_state_manifest,
        previous_state_frame=previous_state_frame,
        decision_prices=decision_prices,
    )
    kernel = PaperExecutionKernelV4()
    result_frame, transition_events, closing_cash = kernel.execute(
        config,
        plan_frame,
        holdings=opening.settled_holdings,
        opening_cash=opening.settled_cash,
        decision_market=decision_market,
        execution_market=execution_market,
        execution_facts=execution_facts,
        suspended=(
            set(suspended)
            | set(action_book.schedule["excluded_instruments"])
        ),
    )
    if closing_cash < -1e-9:
        raise ContractError("v4 paper fills create negative available cash")
    engine = PaperExecutionEngine()
    holdings = engine._closing_holdings(
        {
            str(row["instrument"]): row
            for row in opening.settled_holdings
        },
        transition_events,
        same_session_prior_state=True,
    )
    quantities = {
        name: int(row["quantity"]) for name, row in holdings.items()
    }
    close = action_book.close_session(config["execution_date"], quantities)
    tax_close = opening.tax_book.close_session(
        config["execution_date"],
        closing_holdings=quantities,
    )
    valuation = value_paper_v4_close(
        day=config["execution_date"],
        holdings=holdings,
        book=action_book,
        market=execution_market,
        facts=execution_facts,
        previous_prices=opening.previous_prices,
    )
    state_rows = [{
        "instrument": name,
        "quantity": int(row["quantity"]),
        "average_cost": float(row["average_cost"]),
        "buy_locked_quantity": int(row["buy_locked_quantity"]),
        "sellable_quantity": (
            int(row["quantity"]) - int(row["buy_locked_quantity"])
        ),
        "market_value": int(row["quantity"]) * valuation.prices[name],
    } for name, row in sorted(holdings.items())]
    state_frame = pd.DataFrame(
        state_rows, columns=PaperPortfolioStateBuilder.COLUMNS,
    ).astype(PaperPortfolioStateBuilder.DTYPES)
    aggregate = kernel.aggregate_reconciliation(
        target_weights,
        plan_frame,
        result_frame,
        opening.input_holdings,
    )
    nav = (
        closing_cash
        + math.fsum(action_book.cash_receivables.values())
        + valuation.stock_receivable_value_cny
        + valuation.holdings_value_cny
        - float(tax_close["tax_payable_cny"])
    )
    manifest = {
        "contract_version": 4,
        "schema_version": "4.0.0",
        "execution_id": config["execution_id"],
        "state_mode": config["state_mode"],
        "decision_date": config["decision_date"],
        "execution_date": config["execution_date"],
        "order_plan_generation_id": plan_manifest["generation_id"],
        "data_file": "data.parquet",
        "data_checksum_sha256": _ZERO_HASH,
        "columns": PaperExecutionKernelV4.RESULT_COLUMNS,
        "dtypes": PaperExecutionKernelV4.RESULT_DTYPES,
        "row_count": int(len(result_frame)),
        "key_uniqueness": ["plan_sequence"],
        "logical_fingerprint": sha256_json(
            engine._canonical_records(result_frame)
        ),
        "serialization_profile_id": "parquet-v1",
        "target_weights_binding": dict(config["target_weights_binding"]),
        "input_state_binding": config["input_state_binding"],
        "initial_state_provenance_sha256": (
            config["initial_state"]["provenance_sha256"]
            if config["state_mode"] == "initial" else None
        ),
        "market_data_binding": _bar_binding(config, "market_data_binding"),
        "execution_market_binding": _bar_binding(config, "execution_market_binding"),
        "calendar_binding": dict(config["calendar_binding"]),
        "suspension_binding": dict(config["suspension_binding"]),
        "corporate_action_binding": dict(config["corporate_action_binding"]),
        "action_calendar_binding": dict(config["action_calendar_binding"]),
        "execution_facts_binding": dict(config["execution_facts_binding"]),
        "corporate_action_model": dict(config["corporate_action_model"]),
        "execution_model": dict(config["execution_model"]),
        "risk_decision_binding": dict(config["risk_decision_binding"]),
        "aggregate_reconciliation": aggregate,
        "reconciliation_tolerance": 1e-6,
        "opening_cash": opening.settled_cash,
        "closing_cash": closing_cash,
        "opening_portfolio_value": opening.opening_nav,
        "closing_portfolio_value": nav,
        "run_id": config["run_id"],
        "created_at": config["created_at"],
        "quality_report_checksum_sha256": _ZERO_HASH,
        "manifest_digest_sha256": _ZERO_HASH,
        "generation_id": _ZERO_HASH,
    }
    manifest.update({
        "dividend_tax_review_binding": dict(config["dividend_tax_review_binding"]),
        "dividend_tax_account_model": dict(config["dividend_tax_account_model"]),
        "opening_tax_debit_cny": opening.tax_debited_cny,
        "sale_day_tax_accrual_cny": math.fsum(
            float(row["tax_cny"]) for row in tax_close["ledger"]
        ),
        "closing_tax_payable_cny": tax_close["tax_payable_cny"],
        "total_dividend_tax_cny": tax_close["total_dividend_tax_cny"],
    })
    manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
        manifest, schema_name="execution_result"
    )
    ModelContractLoader.validate("execution_result", manifest)
    return PaperV4SessionDraft(
        config=dict(config),
        result_frame=result_frame,
        result_manifest=manifest,
        state_frame=state_frame,
        action_snapshot=close["snapshot"],
        action_ledger=opening.settlement_ledger + close["ledger"],
        valuation=valuation,
        closing_cash=closing_cash,
        tax_snapshot=tax_close["snapshot"],
        tax_ledger=opening.tax_ledger + tax_close["ledger"],
        tax_payable_cny=float(tax_close["tax_payable_cny"]),
        total_dividend_tax_cny=float(tax_close["total_dividend_tax_cny"]),
    )


def build_v4_order_plan(
    config: Mapping[str, Any], target_weights: pd.DataFrame,
    action_book: PaperCorporateActionBook,
    decision_prices: Mapping[str, Mapping[str, Any]], *,
    decision_market: Mapping[str, Mapping[str, Any]] | None = None,
    execution_market: Mapping[str, Mapping[str, Any]] | None = None,
    previous_state_manifest: Mapping[str, Any] | None = None,
    previous_state_frame: pd.DataFrame | None = None,
    execution_facts: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], pd.DataFrame]:
    """Plan against the bound execution-day action and tax settlement."""
    opening = prepare_v4_paper_opening(
        config, action_book, previous_state_manifest=previous_state_manifest,
        previous_state_frame=previous_state_frame, decision_prices=decision_prices,
    )
    if config["contract_version"] == 4:
        if execution_facts is None or execution_market is None:
            raise ContractError("v4 paper planning requires execution bars and facts")
        if decision_market is None:
            decision_market = decision_prices
        frame = PaperExecutionKernelV4().plan(
            config,
            target_weights,
            holdings=opening.settled_holdings,
            opening_cash=opening.settled_cash,
            decision_nav=opening.opening_nav,
            decision_prices=decision_prices,
            decision_market=decision_market,
            execution_market=execution_market,
            execution_facts=execution_facts,
        )
        manifest = _kernel_plan_manifest(config, frame)
        manifest.update({
            "dividend_tax_review_binding": dict(config["dividend_tax_review_binding"]),
            "dividend_tax_account_model": dict(config["dividend_tax_account_model"]),
            "opening_tax_debit_cny": opening.tax_debited_cny,
        })
        manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
            manifest, schema_name="order_plan"
        )
        ModelContractLoader.validate("order_plan", manifest)
        return manifest, frame
    frame, residual = PaperOrderPlanner().plan(
        config, target_weights,
        None if config["state_mode"] == "initial" else opening.input_holdings,
        decision_prices, opening_cash=opening.settled_cash,
        carry_forward_prices=opening.previous_prices,
        settled_holdings=opening.settled_holdings,
        execution_facts=execution_facts,
    )
    manifest = {
        "contract_version": config["contract_version"],
        "schema_version": "1.0.0",
        "execution_id": config["execution_id"],
        "state_mode": config["state_mode"],
        "execution_config_generation_id": config["generation_id"],
        "decision_date": config["decision_date"],
        "execution_date": config["execution_date"],
        "data_file": "data.parquet",
        "data_checksum_sha256": _ZERO_HASH,
        "columns": PaperOrderPlanner.COLUMNS,
        "dtypes": PaperOrderPlanner.DTYPES,
        "row_count": int(len(frame)),
        "key_uniqueness": ["plan_sequence"],
        "logical_fingerprint": sha256_json(
            frame.sort_values("plan_sequence", kind="mergesort").to_dict(orient="records")
        ),
        "serialization_profile_id": "parquet-v1",
        "target_weights_binding": dict(config["target_weights_binding"]),
        "input_state_binding": config["input_state_binding"],
        "initial_state_provenance_sha256": (
            config["initial_state"]["provenance_sha256"]
            if config["state_mode"] == "initial" else None
        ),
        "market_data_binding": _bar_binding(config, "market_data_binding"),
        "execution_market_binding": _bar_binding(config, "execution_market_binding"),
        "calendar_binding": dict(config["calendar_binding"]),
        "suspension_binding": dict(config["suspension_binding"]),
        "corporate_action_binding": dict(config["corporate_action_binding"]),
        "action_calendar_binding": dict(config["action_calendar_binding"]),
        "execution_facts_binding": dict(config["execution_facts_binding"]),
        "corporate_action_model": dict(config["corporate_action_model"]),
        "risk_decision_binding": dict(config["risk_decision_binding"]),
        "ordered_cash_residual_sequence": list(residual),
        "run_id": config["run_id"],
        "created_at": config["created_at"],
        "quality_report_checksum_sha256": _ZERO_HASH,
        "manifest_digest_sha256": _ZERO_HASH,
        "generation_id": _ZERO_HASH,
    }
    if config["contract_version"] in {3, 4}:
        manifest.update({
            "dividend_tax_review_binding": dict(config["dividend_tax_review_binding"]),
            "dividend_tax_account_model": dict(config["dividend_tax_account_model"]),
            "opening_tax_debit_cny": opening.tax_debited_cny,
        })
    manifest["generation_id"], manifest["manifest_digest_sha256"] = paper_execution_identities(
        manifest, schema_name="order_plan"
    )
    ModelContractLoader.validate("order_plan", manifest)
    return manifest, frame


def build_v4_paper_session(
    config: Mapping[str, Any], plan_manifest: Mapping[str, Any],
    plan_frame: pd.DataFrame, target_weights: pd.DataFrame,
    action_book: PaperCorporateActionBook,
    decision_prices: Mapping[str, Mapping[str, Any]],
    execution_market: Mapping[str, Mapping[str, Any]],
    execution_facts: Mapping[str, Mapping[str, Any]],
    *,
    decision_market: Mapping[str, Mapping[str, Any]] | None = None,
    suspended: set[str],
    previous_state_manifest: Mapping[str, Any] | None = None,
    previous_state_frame: pd.DataFrame | None = None,
) -> PaperV4SessionDraft:
    """Apply one next-session fill and close the reviewed entitlement book.

    The owning v2/v3 stores verify every bound input and independently replay
    fills, settlement, prices and state transition on publication.
    This builder never signs a quality decision or reads a vendor directly.
    """
    engine = PaperExecutionEngine()
    if (config["contract_version"] not in {2, 3, 4}
            or plan_manifest["contract_version"] != config["contract_version"]):
        raise ContractError("paper session requires matching v2-v4 config and plan")
    if config["contract_version"] == 4:
        if decision_market is None:
            raise ContractError("v4 paper session requires the decision market bars")
        ModelContractLoader.validate("order_plan", dict(plan_manifest))
        return _build_kernel_paper_session(
            config,
            plan_manifest,
            plan_frame,
            target_weights,
            action_book,
            decision_prices,
            decision_market,
            execution_market,
            execution_facts,
            suspended=suspended,
            previous_state_manifest=previous_state_manifest,
            previous_state_frame=previous_state_frame,
        )
    engine._validate_target_weights(target_weights)
    opening = prepare_v4_paper_opening(
        config, action_book, previous_state_manifest=previous_state_manifest,
        previous_state_frame=previous_state_frame, decision_prices=decision_prices,
    )
    input_holdings = opening.input_holdings
    opening_nav = opening.opening_nav
    previous_prices = opening.previous_prices
    engine._validate_plan(config, plan_manifest, plan_frame, input_holdings)
    opening_cash = opening.settled_cash
    day_holdings = {
        str(row["instrument"]): row for row in opening.settled_holdings
    }
    sellable = {
        name: int(row["sellable_quantity"]) for name, row in day_holdings.items()
    }
    rights_excluded = set(action_book.schedule["excluded_instruments"])
    events = engine._execute_orders(
        config, plan_frame, execution_market, set(suspended), rights_excluded,
        opening_cash,
    )
    for event in events:
        if event["order_state"] == "filled" and event["side"] == "sell":
            name = str(event["instrument"])
            quantity = int(event["filled_quantity"])
            if quantity > sellable.get(name, 0):
                raise ContractError("v4 paper sell exceeds day-open sellable shares")
            sellable[name] -= quantity
    holdings = engine._closing_holdings(
        day_holdings, events, same_session_prior_state=True,
    )
    closing_cash = opening_cash + math.fsum(float(event["net_amount"]) for event in events)
    if closing_cash < -1e-9:
        raise ContractError("v4 paper fills create negative available cash")
    close = action_book.close_session(
        config["execution_date"],
        {name: int(row["quantity"]) for name, row in holdings.items()},
    )
    tax_close = None
    if opening.tax_book is not None:
        tax_close = opening.tax_book.close_session(
            config["execution_date"],
            closing_holdings={name: int(row["quantity"]) for name, row in holdings.items()},
        )
    valuation = value_paper_v4_close(
        day=config["execution_date"], holdings=holdings, book=action_book,
        market=execution_market, facts=execution_facts,
        previous_prices=previous_prices,
    )
    rows = [{
        "instrument": name,
        "quantity": int(row["quantity"]),
        "average_cost": float(row["average_cost"]),
        "buy_locked_quantity": int(row["buy_locked_quantity"]),
        "sellable_quantity": int(row["quantity"]) - int(row["buy_locked_quantity"]),
        "market_value": int(row["quantity"]) * valuation.prices[name],
    } for name, row in sorted(holdings.items())]
    state_frame = pd.DataFrame(
        rows, columns=PaperPortfolioStateBuilder.COLUMNS,
    ).astype(PaperPortfolioStateBuilder.DTYPES)
    result_frame = pd.DataFrame(events, columns=engine.COLUMNS).astype(engine.DTYPES)
    aggregate = engine._aggregate_reconciliation(
        config, target_weights, plan_frame, result_frame, opening_nav,
        input_holdings,
    )
    nav = (
        closing_cash + math.fsum(action_book.cash_receivables.values())
        + valuation.stock_receivable_value_cny + valuation.holdings_value_cny
        - (float(tax_close["tax_payable_cny"]) if tax_close is not None else 0.)
    )
    result_manifest = {
        "contract_version": config["contract_version"],
        "schema_version": "1.0.0",
        "execution_id": config["execution_id"],
        "state_mode": config["state_mode"],
        "decision_date": config["decision_date"],
        "execution_date": config["execution_date"],
        "order_plan_generation_id": plan_manifest["generation_id"],
        "data_file": "data.parquet",
        "data_checksum_sha256": _ZERO_HASH,
        "columns": engine.COLUMNS,
        "dtypes": engine.DTYPES,
        "row_count": int(len(result_frame)),
        "key_uniqueness": ["plan_sequence"],
        "logical_fingerprint": sha256_json(engine._canonical_records(result_frame)),
        "serialization_profile_id": "parquet-v1",
        "target_weights_binding": dict(config["target_weights_binding"]),
        "input_state_binding": config["input_state_binding"],
        "initial_state_provenance_sha256": (
            config["initial_state"]["provenance_sha256"]
            if config["state_mode"] == "initial" else None
        ),
        "market_data_binding": _bar_binding(config, "market_data_binding"),
        "execution_market_binding": _bar_binding(config, "execution_market_binding"),
        "calendar_binding": dict(config["calendar_binding"]),
        "suspension_binding": dict(config["suspension_binding"]),
        "corporate_action_binding": dict(config["corporate_action_binding"]),
        "action_calendar_binding": dict(config["action_calendar_binding"]),
        "execution_facts_binding": dict(config["execution_facts_binding"]),
        "corporate_action_model": dict(config["corporate_action_model"]),
        "risk_decision_binding": dict(config["risk_decision_binding"]),
        "aggregate_reconciliation": aggregate,
        "reconciliation_tolerance": 1e-6,
        "opening_cash": opening_cash,
        "closing_cash": closing_cash,
        "opening_portfolio_value": opening_nav,
        "closing_portfolio_value": nav,
        "run_id": config["run_id"],
        "created_at": config["created_at"],
        "quality_report_checksum_sha256": _ZERO_HASH,
        "manifest_digest_sha256": _ZERO_HASH,
        "generation_id": _ZERO_HASH,
    }
    if tax_close is not None:
        result_manifest.update({
            "dividend_tax_review_binding": dict(config["dividend_tax_review_binding"]),
            "dividend_tax_account_model": dict(config["dividend_tax_account_model"]),
            "opening_tax_debit_cny": opening.tax_debited_cny,
            "sale_day_tax_accrual_cny": math.fsum(
                float(row["tax_cny"]) for row in tax_close["ledger"]
            ),
            "closing_tax_payable_cny": tax_close["tax_payable_cny"],
            "total_dividend_tax_cny": tax_close["total_dividend_tax_cny"],
        })
    result_manifest["generation_id"], result_manifest["manifest_digest_sha256"] = paper_execution_identities(
        result_manifest, schema_name="execution_result"
    )
    ModelContractLoader.validate("execution_result", result_manifest)
    return PaperV4SessionDraft(
        config=dict(config), result_frame=result_frame,
        result_manifest=result_manifest, state_frame=state_frame,
        action_snapshot=close["snapshot"],
        action_ledger=opening.settlement_ledger + close["ledger"],
        valuation=valuation, closing_cash=closing_cash,
        tax_snapshot=(tax_close["snapshot"] if tax_close is not None else None),
        tax_ledger=(opening.tax_ledger + tax_close["ledger"]
                    if tax_close is not None and opening.tax_ledger is not None else None),
        tax_payable_cny=(float(tax_close["tax_payable_cny"])
                         if tax_close is not None else 0.),
        total_dividend_tax_cny=(float(tax_close["total_dividend_tax_cny"])
                                if tax_close is not None else 0.),
    )
