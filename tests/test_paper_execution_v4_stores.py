"""End-to-end v4 paper partitions use the shared execution kernel."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from tests.review_key import REVIEWER_PRIVATE_KEY
from tests.test_backtest_v4_corporate_action_engine import NAME
from tests.test_backtest_v5_domestic_individual_tax import DAYS
from tests.test_paper_execution_contracts import _reidentify_paper
from tests.test_paper_execution_phase4 import _risk
from tests.test_paper_v3_stores import _book, _environment
from uq.contracts.model_layer import (
    ModelContractLoader,
    create_reviewed_quality_decision,
    initial_state_provenance_sha256,
)
from uq.errors import ContractError
from uq.execution.stores import (
    ExecutionConfigV4Store,
    ExecutionResultV4Store,
    OrderPlanV4Store,
    PaperPortfolioStateV4Store,
)
from uq.execution.v4_session import build_v4_order_plan, build_v4_paper_session
from uq.risk.publication import ConfigPublicationBinding


def _review(family: str, generation: str) -> dict:
    checks = {
        "execution_config_v4": [
            "schema_valid", "event_calendar_facts_readback",
            "issuer_tax_review_readback", "execution_model_readback",
            "risk_decision_bound",
        ],
        "order_plan_v4": [
            "schema_valid", "config_lineage_readback", "action_binding_match",
            "shared_kernel_plan_replayed", "tax_opening_replayed",
            "payload_checksum",
        ],
        "execution_result_v4": [
            "schema_valid", "plan_lineage_readback", "action_binding_match",
            "shared_kernel_replay", "tax_result_replayed", "payload_checksum",
        ],
        "paper_portfolio_state_v4": [
            "schema_valid", "result_lineage_readback",
            "action_book_snapshot_readback",
            "shared_kernel_transition_replayed",
            "tax_book_transition_replayed", "claims_nav_reconciled",
            "payload_checksum",
        ],
    }[family]
    return create_reviewed_quality_decision(
        binding_type=family,
        policy="reject_all",
        status="passed",
        checks=[{
            "name": name,
            "threshold": True,
            "observed": True,
            "level": "error",
            "result": "passed",
        } for name in checks],
        errors=[],
        warnings=[],
        producer_code_fingerprint="a" * 64,
        private_key_pem=REVIEWER_PRIVATE_KEY,
        subject_generation_id=generation,
    )


def _v4_environment(tmp_path: Path):
    config, paper_root, action_root, market_root, review_path, _ = _environment(tmp_path)
    config.update({
        "contract_version": 4,
        "schema_version": "4.0.0",
        "generation_id": "0" * 64,
        "manifest_digest_sha256": "0" * 64,
        "execution_model": {
            "execution_price_basis": "execution_open_replay",
            "sell_before_buy": True,
            "cash_clipping": "round_down_to_lot",
            "volume_participation_cap": 0.001,
            "fill_rate_multiplier": 1.0,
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
    config["initial_state"]["provenance_sha256"] = initial_state_provenance_sha256(
        config["initial_state"]
    )
    _reidentify_paper(config, "execution_config")
    return config, paper_root, action_root, market_root, review_path


def test_v4_paper_partitions_publish_and_read_back_partial_fill(tmp_path: Path):
    config, paper_root, action_root, market_root, review_path = _v4_environment(tmp_path)
    risk = _risk(config)
    common = {
        "action_root": action_root,
        "market_root": market_root,
        "tax_review_path": review_path,
    }
    config_store = ExecutionConfigV4Store(paper_root, **common)
    config_store.publish(
        config,
        quality_decision=_review("execution_config_v4", config["generation_id"]),
        risk_decision=risk,
        config_publication=ConfigPublicationBinding(
            decision=risk,
            config_generation_id=config["generation_id"],
        ),
    )
    config = config_store.read(config["generation_id"])
    target = pd.DataFrame({"instrument": [NAME], "weight": [1.0]})
    prices = {NAME: {"close": 10.0}}
    decision_market = {
        NAME: {"close": 10.0, "volume": 100000.0, "status": "trading"}
    }
    execution_market = {
        NAME: {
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
        NAME: {
            "instrument": NAME,
            "board": "main",
            "is_st": False,
            "suspended": False,
            "has_price_limit": True,
            "limit_up": 11.0,
            "limit_down": 9.0,
            "limit_reference_price": 10.0,
            "raw_previous_close": 10.0,
            "buy_lot": 100,
            "min_buy_shares": 100,
            "sell_lot": 1,
            "industry": "finance",
        }
    }
    plan_manifest, plan_frame = build_v4_order_plan(
        config,
        target,
        _book(config, action_root, review_path),
        prices,
        decision_market=decision_market,
        execution_market=execution_market,
        execution_facts=facts,
    )
    assert plan_frame.loc[0, "requested_quantity"] == 1000
    plan_store = OrderPlanV4Store(paper_root, **common)
    plan_store.publish(
        plan_manifest,
        plan_frame,
        quality_decision=lambda generation: _review("order_plan_v4", generation),
        risk_decision=risk,
    )
    plan_manifest, plan_frame = plan_store.read(plan_manifest["generation_id"])

    draft = build_v4_paper_session(
        config,
        plan_manifest,
        plan_frame,
        target,
        _book(config, action_root, review_path),
        prices,
        execution_market,
        facts,
        decision_market=decision_market,
        suspended=set(),
    )
    assert draft.result_frame.loc[0, "order_state"] == "partially_filled"
    assert draft.result_frame.loc[0, "filled_quantity"] == 100
    result_store = ExecutionResultV4Store(paper_root, **common)
    result_store.publish(
        draft.result_manifest,
        draft.result_frame,
        quality_decision=lambda generation: _review(
            "execution_result_v4", generation
        ),
    )
    result_manifest, result_frame = result_store.read(
        draft.result_manifest["generation_id"]
    )
    state_manifest = draft.state_manifest(result_manifest)
    state_store = PaperPortfolioStateV4Store(paper_root, **common)
    state_store.publish(
        state_manifest,
        draft.state_frame,
        quality_decision=lambda generation: _review(
            "paper_portfolio_state_v4", generation
        ),
    )
    restored, restored_frame = state_store.read(state_manifest["generation_id"])

    assert restored["contract_version"] == 4
    assert restored["execution_model"] == config["execution_model"]
    assert result_frame.loc[0, "net_price"] > 10.0
    assert restored_frame.loc[0, "quantity"] == 100
    assert restored["portfolio_value_cny"] > 0


def test_v4_config_rejects_a_model_disabled_by_quantity_policy(tmp_path: Path):
    config, _paper_root, _action_root, _market_root, _review_path = _v4_environment(tmp_path)
    config["quantity_policy"]["partial_fills"] = False
    _reidentify_paper(config, "execution_config")
    with pytest.raises(ContractError):
        ModelContractLoader.validate("execution_config", config)
