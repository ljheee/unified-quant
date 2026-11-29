"""Continuous shared-kernel paper v4 stage publishes and reuses four stores."""

from __future__ import annotations

from copy import deepcopy

from tests.test_paper_v5_stage_adapter import _plan, _run, _stage
from tests.review_key import REVIEWER_PRIVATE_KEY
from uq.contracts.model_layer import create_reviewed_quality_decision
from uq.execution.kernel_v4_stage_adapter import PaperExecutionKernelV4StageAdapter
from uq.execution.stores import (
    ExecutionConfigV4Store,
    ExecutionResultV4Store,
    OrderPlanV4Store,
    PaperPortfolioStateV4Store,
)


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


def test_shared_kernel_v4_stage_publishes_and_reuses_continuous_chain(tmp_path):
    old_adapter, portfolio, _old_qualities, _config, review_path = _stage(tmp_path)
    template = deepcopy(old_adapter.template)
    template.update({
        "template_version": "5.0.0",
        "execution_model": {
            "execution_price_basis": "execution_open_replay",
            "sell_before_buy": True,
            "cash_clipping": "round_down_to_lot",
            "volume_participation_cap": 0.1,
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
    template["quantity_policy"]["partial_fills"] = True
    template["price_policy"]["order_pricing_basis"] = "execution_open_replay"
    paper_root = tmp_path / "paper-kernel-v4"
    common = {
        "action_root": tmp_path / "actions",
        "market_root": tmp_path / "market",
        "tax_review_path": review_path,
    }
    adapter = PaperExecutionKernelV4StageAdapter(
        template,
        market=old_adapter.market,
        config_store=ExecutionConfigV4Store(paper_root, **common),
        plan_store=OrderPlanV4Store(paper_root, **common),
        result_store=ExecutionResultV4Store(paper_root, **common),
        state_store=PaperPortfolioStateV4Store(paper_root, **common),
    )
    def quality_for(family: str):
        def resolve(generation: str, _content: str | None = None) -> dict:
            return _review(f"{family}_v4", generation)
        return resolve

    qualities = {
        family: quality_for(family)
        for family in (
            "execution_config", "order_plan", "execution_result",
            "paper_portfolio_state",
        )
    }
    first = _run(adapter, portfolio, qualities, tmp_path)
    assert len(first.bindings) == 20
    assert all("-v4/" in row["physical_path"] for row in first.bindings)
    retry = _run(adapter, portfolio, qualities, tmp_path)
    assert retry.bindings == first.bindings
