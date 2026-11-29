"""Request v12 selects the reviewed paper execution template v5."""

from __future__ import annotations

from copy import deepcopy

import pytest

from tests.test_research_v11_tax_paper import _request
from uq.contracts.model_layer import ModelContractLoader, research_contract_identities
from uq.errors import ContractError
from uq.research_chain.cli import _dry_run
from uq.research_chain.contracts import research_request_schema_name
from uq.research_chain.resolver import stage_plan_for_request


def _v12_request(tmp_path):
    request, _adapter, _review_path = _request(tmp_path)
    ModelContractLoader.validate("research_run_request_v11", request)
    template = deepcopy(request["paper_execution_template"])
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
    request["contract_version"] = 12
    request["schema_version"] = "12.0.0"
    request["paper_execution_template"] = template
    request["request_content_generation_id"] = "0" * 64
    request["manifest_digest_sha256"] = "0" * 64
    request["request_content_generation_id"], request["manifest_digest_sha256"] = (
        research_contract_identities(
            request, schema_name="research_run_request_v12"
        )
    )
    return request, template


def test_v12_template_and_request_validate_and_dry_run_route(tmp_path):
    request, template = _v12_request(tmp_path)

    ModelContractLoader.validate("paper_execution_template_v5", template)
    ModelContractLoader.validate("research_run_request_v12", request)
    assert research_request_schema_name(request) == "research_run_request_v12"
    assert stage_plan_for_request(request) == stage_plan_for_request(
        {"contract_version": 11}
    )
    assert _dry_run(request, data_root=tmp_path)["status"] == "dry_run_published"


def test_v5_template_and_v12_request_reject_old_all_or_none_semantics(tmp_path):
    request, template = _v12_request(tmp_path)
    template["quantity_policy"]["partial_fills"] = False
    with pytest.raises(ContractError):
        ModelContractLoader.validate("paper_execution_template_v5", template)

    template["quantity_policy"]["partial_fills"] = True
    template["price_policy"]["order_pricing_basis"] = "decision_close_estimate"
    with pytest.raises(ContractError):
        ModelContractLoader.validate("paper_execution_template_v5", template)
